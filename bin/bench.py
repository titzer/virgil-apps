#!/usr/bin/env python3
"""Benchmark runner, live results server, and report generator.

  bench.py list                                    show configurations and benchmarks
  bench.py run -c x86-64-darwin@o1,x86-64-darwin@o3 tiny [apps...]
  bench.py serve                                   live UI at http://localhost:8017
  bench.py report results/<run>.jsonl [-o out.html]

A run is a stream of JSON lines: one "meta" record, then one "s" record per sample.
"serve" launches "run --out - --control" as a child and only speaks to it through
stdin/stdout, so that the child can later live on another machine (e.g. over ssh).

A configuration is <target>[@<opts>][:<runtime>], where <opts> names a file
config/V3C_OPTS@<opts> and <runtime> selects config/run-<target>@<runtime>.
The first configuration is the baseline. Standard library only.
"""
import argparse, hashlib, json, os, platform, random, re, select, shutil, signal
import statistics, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
APPS, OUT, CONFIG, RESULTS = (os.path.join(ROOT, d) for d in ("apps", "out", "config", "results"))
INDEX = os.path.join(ROOT, "viz", "index.html")
SIZES = ["tiny", "small", "large", "huge"]
MAX_CONFIGS = 8        # the UI has 8 distinguishable colors
NATIVE = re.compile(r"^(x86|x86-64|arm64|riscv64)-(darwin|linux)$")


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def output_of(*cmd):
    try:
        return subprocess.run(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              universal_newlines=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------------------------------------------------------------- discovery

def split_config(name):
    compiled, _, runtime = name.partition(":")
    target, _, opts = compiled.partition("@")
    return compiled, target, opts, runtime


def binary_path(app, compiled):
    base = os.path.join(OUT, compiled, app + "." + compiled)
    for ext in (".wasm", ".jar", ""):     # jar targets also leave a script at the bare name
        if os.path.isfile(base + ext):
            return base + ext
    return None


def argv_for(app, config):
    """The command for an app, bypassing the bash runners where possible: they
    add several milliseconds, which swamps tiny benchmarks."""
    compiled, target, _, runtime = split_config(config)
    path = binary_path(app, compiled)
    if path is None:
        return None
    if NATIVE.match(target):
        return [path]
    if target == "jar":
        return [os.path.join(CONFIG, "java"), "-jar", path]
    if runtime == "wizeng":
        return [os.path.join(CONFIG, "wizeng"), "--dir=.", path]
    runner = os.path.join(CONFIG, "run-" + target + ("@" + runtime if runtime else ""))
    return [runner, os.path.join(OUT, compiled), app + "." + compiled]


def benchmarks():
    """Maps each benchmark to its arguments for each size."""
    result = {}
    for app in sorted(os.listdir(APPS)):
        sizes = {s: read(os.path.join(APPS, app, "args-" + s)).split() for s in SIZES
                 if os.path.isfile(os.path.join(APPS, app, "args-" + s))}
        if sizes:
            result[app] = sizes
    return result


def compiler_mtime():
    try:
        return os.stat(os.path.join(CONFIG, "v3c")).st_mtime
    except OSError:
        return 0


def configurations():
    """All configurations that can run (or be compiled to run) on this host."""
    apps, newest = benchmarks(), compiler_mtime()
    opts = sorted(f.partition("@")[2] for f in os.listdir(CONFIG) if f.startswith("V3C_OPTS@"))
    compiled_dirs = os.listdir(OUT) if os.path.isdir(OUT) else []
    result = []
    for runner in sorted(f[4:] for f in os.listdir(CONFIG) if f.startswith("run-")):
        target, _, runtime = runner.partition("@")
        names = [d for d in compiled_dirs if d.partition("@")[0] == target]
        if NATIVE.match(target) and names:
            names += [target + "@" + o for o in opts]
        for compiled in sorted(set(names)):
            opt = compiled.partition("@")[2]
            times = [os.stat(p).st_mtime for p in (binary_path(a, compiled) for a in apps) if p]
            result.append({
                "name": compiled + (":" + runtime if runtime else ""),
                "flags": read(os.path.join(CONFIG, "V3C_OPTS@" + opt)).strip() if opt else "",
                "built": len(times),
                "stale": sum(t < newest for t in times),
                "newest": max(times) if times else None,
                "missing": [a for a in apps if not binary_path(a, compiled)],
            })
    return result


# ---------------------------------------------------------------- running

class Runner:
    def __init__(self, emit, timeout):
        self.emit, self.timeout, self.pid, self.timed_out = emit, timeout, 0, False
        self.null_in = os.open(os.devnull, os.O_RDONLY)
        self.null_out = os.open(os.devnull, os.O_WRONLY)
        signal.signal(signal.SIGALRM, self.on_alarm)
        signal.signal(signal.SIGTERM, self.on_term)

    def on_alarm(self, *_):
        self.timed_out = True
        self.kill()

    def on_term(self, *_):
        self.kill()
        sys.exit(1)

    def kill(self):
        if self.pid:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def run(self, argv, out=None):
        """Runs once and returns a sample. Blocks in wait4, since polling for
        exit would quantize the measured time."""
        out = self.null_out if out is None else out
        actions = [(os.POSIX_SPAWN_DUP2, self.null_in, 0), (os.POSIX_SPAWN_DUP2, out, 1),
                   (os.POSIX_SPAWN_DUP2, out, 2)]
        self.timed_out = False
        signal.setitimer(signal.ITIMER_REAL, self.timeout)
        start = time.perf_counter_ns()
        self.pid = os.posix_spawn(argv[0], argv, os.environ, file_actions=actions)
        _, status, usage = os.wait4(self.pid, 0)
        wall = time.perf_counter_ns() - start
        self.pid = 0
        signal.setitimer(signal.ITIMER_REAL, 0)
        rss = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        return {"w": wall, "u": round(usage.ru_utime * 1e6), "k": round(usage.ru_stime * 1e6),
                "r": rss, "x": status}

    def failure(self, sample, tail=""):
        if self.timed_out:
            return "timed out after %gs" % self.timeout
        status = sample["x"]
        if os.WIFSIGNALED(status):
            what = "killed by signal %d" % os.WTERMSIG(status)
        else:
            what = "exit code %d" % os.WEXITSTATUS(status)
        return what + (": " + tail if tail else "")

    def warmup(self, argv):
        """An unmeasured first run: it pays for one-time costs (page cache, code
        signing, Rosetta translation). Returns (sample, output hash, output tail)."""
        with tempfile.TemporaryFile() as f:
            sample = self.run(argv, f.fileno())
            f.seek(0)
            digest, tail = hashlib.sha1(), b""
            for chunk in iter(lambda: f.read(1 << 16), b""):
                digest.update(chunk)
                tail = (tail + chunk)[-300:]
        return sample, digest.hexdigest()[:12], tail.decode("utf-8", "replace").strip()


def precision(samples, rng, resamples=200):
    """Widest 99% bootstrap half-width, over configurations, of the median
    relative to the baseline's median."""
    def medians(xs):
        return [statistics.median(rng.choices(xs, k=len(xs))) for _ in range(resamples)]
    base, *others = [medians(xs) for xs in samples]
    mid = statistics.median(samples[0])
    ratios = [[o / b for o, b in zip(other, base)] for other in others] or [[b / mid for b in base]]
    widths = []
    for r in ratios:
        r.sort()
        widths.append((r[-1 - resamples // 200] - r[resamples // 200]) / 2)
    return max(widths)


class Bench:
    def __init__(self, name, commands):
        self.name, self.commands = name, commands     # config -> argv
        self.samples = {c: [] for c in commands}
        self.rounds = self.extra = 0
        self.spent = 0.0
        self.warm = self.finished = False


def results_without(path, configs):
    """Reads the results of a run, leaving out some configurations."""
    records = [json.loads(l) for l in read(path).splitlines()]
    if not records or records[0]["t"] != "meta":
        sys.exit("error: cannot read " + path)
    gone = set(configs) | {c + " (A/A)" for c in configs}
    return records[0], [r for r in records[1:] if r.get("c", "") not in gone and r["t"] in ("s", "warm", "fail", "end")]


def run_benchmarks(opts, emit, control):
    apps = benchmarks()
    names = opts.apps or list(apps)
    unknown = [a for a in names if a not in apps]
    if unknown:
        sys.exit("error: no such benchmark: " + " ".join(unknown))
    configs = opts.configs
    labels = {c: c for c in configs}
    if opts.aa:     # the baseline against itself: any "difference" is a false alarm
        labels[configs[0] + " (A/A)"] = configs[0]
    old, kept = results_without(opts.into, configs) if opts.into else ({"configs": [], "benchmarks": []}, [])
    replaced = [c + " (A/A)" for c in configs if c + " (A/A)" not in labels]
    if opts.keep is not None:
        dropped = [c["name"] for c in old["configs"] if c["name"].replace(" (A/A)", "") not in opts.keep.split(",") + configs]
        replaced += dropped
        kept = [r for r in kept if r.get("c") not in dropped]
    shown = {c["name"]: c for c in old["configs"] if c["name"] not in replaced}     # in the order of the old run
    if len(set(shown) | set(labels)) > MAX_CONFIGS:
        sys.exit("error: at most %d configurations" % MAX_CONFIGS)
    old_info = {b["name"]: b for b in old["benchmarks"]}
    benches, info = [], []
    for name in names:
        if opts.size not in apps[name]:
            continue
        args, commands, builds = apps[name][opts.size], {}, {}
        for label, config in labels.items():
            argv = argv_for(name, config)
            if argv:
                st = os.stat(binary_path(name, split_config(config)[0]))
                commands[label] = argv + args
                builds[label] = {"bytes": st.st_size, "mtime": st.st_mtime}
        before = old_info.pop(name, {"builds": {}})["builds"]
        builds = {**{c: b for c, b in before.items() if c in shown and c not in labels}, **builds}
        if builds:
            info.append({"name": name, "args": " ".join(args), "builds": builds})
        if commands:
            benches.append(Bench(name, commands))
    if not benches:
        sys.exit("error: nothing to run: no selected benchmark is compiled for these configurations")

    flags = {c["name"]: c["flags"] for c in configurations()}
    shown.update({l: {"name": l, "flags": flags.get(c, "")} for l, c in labels.items()})
    separate = {c: t for c, t in old.get("separate", {}).items() if c in shown}
    if set(shown) - set(labels):
        separate.update({l: time.time() for l in labels})
    host = {"system": platform.system(), "machine": platform.machine(), "cpus": os.cpu_count(),
            "cpu": output_of("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor()}
    emit({"t": "meta", "time": time.time(), "size": opts.size, "host": host,
          "configs": list(shown.values()),
          "benchmarks": info,
          "measuring": list(labels),    # the others are copied from an earlier run
          "separate": separate,         # configurations not measured alongside the others
          "translated": host["system"] == "Darwin" and host["machine"] == "arm64"
                        and any(split_config(c)[1].startswith("x86") for c in shown),
          "commit": output_of("git", "rev-parse", "--short", "HEAD"),
          "dirty": bool(output_of("git", "status", "--porcelain", "-uno")),
          "compiler": (output_of(os.path.join(CONFIG, "v3c"), "-version").splitlines() or [""])[0],
          "compiler_mtime": compiler_mtime(),
          "params": {k: getattr(opts, k) for k in ("min", "max", "precision", "budget", "timeout")}})

    runner, rng, began = Runner(emit, opts.timeout), random.Random(), time.time()
    by_name = {b.name: b for b in benches}
    listed = {b["name"] for b in info}
    for bench in benches:
        bench.samples = {c: [] for c in shown if c in bench.commands or c not in labels}
    for r in kept:
        if r["b"] not in listed or (r["t"] == "end" and r["b"] in by_name):
            continue
        emit(r)
        if r["t"] == "s" and r["b"] in by_name:
            by_name[r["b"]].samples[r["c"]].append(r["w"])
    for bench in benches:       # leaves out configurations without samples
        bench.samples = {c: xs for c, xs in bench.samples.items() if xs or c in bench.commands}

    def drop(bench, config, message):
        del bench.commands[config], bench.samples[config]
        emit({"t": "fail", "b": bench.name, "c": config, "m": message})

    def one_round(bench):
        started = time.time()
        if not bench.warm:
            bench.warm = True
            for config, argv in list(bench.commands.items()):
                sample, digest, tail = runner.warmup(argv)
                if sample["x"]:
                    drop(bench, config, runner.failure(sample, tail))
                else:
                    emit({"t": "warm", "b": bench.name, "c": config, "h": digest, "w": sample["w"]})
            started = time.time()       # the budget is for measurements
        order = list(bench.commands)
        rng.shuffle(order)              # so that no configuration always follows another
        for config in order:
            sample = runner.run(bench.commands[config])
            if sample["x"]:
                drop(bench, config, runner.failure(sample))
                continue
            bench.samples[config].append(sample["w"])
            sample.pop("x")
            emit({"t": "s", "b": bench.name, "c": config, "i": bench.rounds,
                  "at": round(time.time() - began, 3), **sample})
        bench.rounds += 1
        bench.spent += time.time() - started
        if not bench.commands:
            bench.extra, bench.finished = 0, True
        elif bench.extra > 0:
            bench.extra -= 1
        elif not bench.finished:
            why = None
            if bench.rounds >= opts.max:
                why = "max"
            elif bench.rounds >= 3 and bench.spent >= opts.budget:
                why = "budget"
            elif bench.rounds >= opts.min and bench.rounds % 5 == 0 and \
                    precision(list(bench.samples.values()), rng) <= opts.precision / 100:
                why = "precise"
            if why:
                bench.finished = True
                emit({"t": "end", "b": bench.name, "why": why})

    def poll(wait):
        """Handles pending commands; returns False when asked to stop."""
        while control and select.select([sys.stdin], [], [], None if wait else 0)[0]:
            wait = False
            line = sys.stdin.readline()
            if not line:                # the controller went away
                return False
            command = json.loads(line)
            if command["cmd"] == "stop":
                return False
            if command["cmd"] == "more" and command["b"] in by_name:
                bench = by_name[command["b"]]
                if bench.commands:
                    bench.extra += int(command["n"])
        return True

    try:
        while True:
            # Visit benchmarks round-robin, so slow drift hits all of them equally,
            # except that explicitly requested samples go first.
            pending = [b for b in benches if b.extra] or [b for b in benches if not b.finished]
            if not pending:
                if not control:
                    break
                emit({"t": "idle"})
                if not poll(True):
                    break
                emit({"t": "busy"})
                continue
            urgent = bool(pending[0].extra)
            for bench in pending:
                if not poll(False):
                    emit({"t": "done", "why": "stopped"})
                    return benches
                if not urgent and any(b.extra for b in benches):
                    break
                one_round(bench)
        emit({"t": "done", "why": "complete"})
    except KeyboardInterrupt:
        runner.kill()
        emit({"t": "done", "why": "interrupted"})
    return benches


def new_run_path(size):
    os.makedirs(RESULTS, exist_ok=True)
    stem = time.strftime("%Y%m%d-%H%M%S-") + size
    path, n = os.path.join(RESULTS, stem + ".jsonl"), 2
    while os.path.exists(path):
        path, n = os.path.join(RESULTS, "%s-%d.jsonl" % (stem, n)), n + 1
    return path


def cmd_run(opts):
    to_stdout = opts.out == "-"
    path = None if to_stdout else os.path.abspath(opts.out or new_run_path(opts.size))
    baseline = opts.configs[0]
    if opts.into:
        opts.into = os.path.abspath(opts.into)
        if path and os.path.realpath(path) == os.path.realpath(opts.into):
            sys.exit("error: --out would overwrite the results given by --into")
        baseline = results_without(opts.into, [])[0]["configs"][0]["name"]
    os.chdir(ROOT)      # arguments name files relative to the root
    out = sys.stdout if to_stdout else open(path, "w")
    count = [0]

    def emit(record):
        out.write(json.dumps(record, separators=(",", ":")) + "\n")
        out.flush()
        if not to_stdout:
            count[0] += record["t"] == "s"
            if record["t"] == "fail":
                print("\r%s %s: %s" % (record["b"], record["c"], record["m"]), file=sys.stderr)
            elif sys.stderr.isatty():
                print("\r%d samples" % count[0], end="", file=sys.stderr, flush=True)

    benches = run_benchmarks(opts, emit, opts.control)
    if to_stdout:
        return
    print("\nMedian wall time in ms (change from %s)" % baseline, file=sys.stderr)
    for b in benches:
        cells, base = [], None
        for config, xs in b.samples.items():
            if not xs:
                continue
            mid = statistics.median(xs) / 1e6
            if config == baseline:
                base = mid
                cells.append("%10.2f          " % mid)
            else:
                cells.append("%10.2f %s" % (mid, "(%+6.1f%%)" % (100 * mid / base - 100) if base else ""))
        print("%-16s n=%-4d %s" % (b.name, b.rounds, " ".join(cells)), file=sys.stderr)
    print(os.path.relpath(path), file=sys.stderr)


# ---------------------------------------------------------------- report

def cmd_report(opts):
    data = {"id": os.path.basename(opts.run)[:-6], "lines": read(opts.run)}
    if not data["lines"]:
        sys.exit("error: cannot read " + opts.run)
    embedded = json.dumps(data).replace("<", "\\u003c")
    marker = '<script id="embedded" type="application/json">'
    html = read(INDEX).replace(marker, marker + embedded, 1)
    path = opts.output or opts.run[:-6] + ".html"
    with open(path, "w") as f:
        f.write(html)
    print(path)


# ---------------------------------------------------------------- server

class Busy(Exception):
    pass


class Session:
    """At most one benchmark run or compile job at a time: compiling while
    measuring would disturb the measurements."""
    def __init__(self):
        self.lock = threading.Lock()
        self.child = self.run_id = None
        self.state = "none"
        self.job = self.into = self.error = None
        self.queue = []         # entries: into (a run id, or None), configs, and what start() needs
        self.closing = False

    def running(self):
        return self.child is not None and self.child.poll() is None

    def submit(self, entry):
        """Runs an entry now, or once everything before it is done. Returns the id
        of its results if it started."""
        with self.lock:
            same = [e for e in self.queue if entry["into"] and e["into"] == entry["into"]]
            if same:        # measure them together, interleaved
                same[0]["keep"] = entry["keep"]
                same[0]["configs"] += [c for c in entry["configs"] if c not in same[0]["configs"]]
                return None
            self.queue.append(entry)
            return self.advance()

    def cancel(self, index, config):
        with self.lock:
            if 0 <= index < len(self.queue) and config in self.queue[index]["configs"]:
                entry = self.queue[index]
                entry["configs"].remove(config)
                if not entry["configs"]:
                    del self.queue[index]

    def advance(self):
        """Starts the next queued entry if nothing is in progress. Needs the lock."""
        if self.closing or not self.queue or (self.job and self.job["active"]) or \
                (self.running() and self.state != "idle"):
            return None
        return self.start(self.queue.pop(0))

    def advance_later(self):
        with self.lock:
            while self.queue:
                try:
                    self.advance()
                    return
                except (ValueError, OSError) as e:      # nobody is waiting for the reply
                    self.error = "A queued run could not start: %s" % e

    def start(self, entry):
        args, into = ["--configs", ",".join(entry["configs"])], None
        if entry["into"]:       # as the earlier run did, into a copy of its results
            into = os.path.join(RESULTS, entry["into"] + ".jsonl")
            with open(into) as f:
                meta = json.loads(f.readline())
            known = benchmarks()
            entry = {**entry, "params": meta["params"], "size": meta["size"],
                     "apps": [b["name"] for b in meta["benchmarks"] if b["name"] in known]}
            args += ["--into", into, "--keep", ",".join(entry["keep"])]
        for k, v in entry["params"].items():
            args += ["--" + k, str(v)]
        if entry.get("aa"):
            args.append("--aa")
        self.stop_child()
        path = new_run_path(entry["size"])
        log = open(path, "w")
        child = subprocess.Popen(
            [sys.executable, os.path.realpath(__file__), "run", "--out", "-", "--control"]
            + args + [entry["size"]] + entry["apps"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, start_new_session=True)
        first = child.stdout.readline()
        if not first:
            message = child.stderr.read().strip()
            log.close()
            os.unlink(path)
            raise ValueError(message or "the runner failed to start")
        log.write(first)
        log.flush()
        self.child, self.run_id, self.into = child, os.path.basename(path)[:-6], entry["into"]
        self.state, self.error = "running", None
        threading.Thread(target=self.pump, args=(child, log), daemon=True).start()
        threading.Thread(target=lambda: sys.stderr.write(child.stderr.read()), daemon=True).start()
        return self.run_id

    def status(self):
        return {"live": self.run_id if self.running() else None, "state": self.state, "into": self.into,
                "job": self.job, "error": self.error,
                "queue": [{"into": e["into"], "configs": e["configs"]} for e in self.queue]}

    def pump(self, child, log):
        for line in child.stdout:
            log.write(line)
            log.flush()
            for state, tag in (("idle", '{"t":"idle"'), ("running", '{"t":"busy"')):
                if line.startswith(tag):
                    with self.lock:
                        if child is self.child:
                            self.state = state
                    if state == "idle":     # elsewhere, since starting a run ends this one
                        threading.Thread(target=self.advance_later, daemon=True).start()
        log.close()
        child.wait()
        with self.lock:
            if child is self.child:
                self.state = "none"
        self.advance_later()

    def send(self, command):
        if not self.running():
            raise ValueError("nothing is running")
        self.child.stdin.write(json.dumps(command) + "\n")
        self.child.stdin.flush()

    def stop_child(self):
        if self.running():
            self.child.terminate()
            self.child.wait()

    def compile(self, config, rebuild):
        compiled, _, _, _ = split_config(config)
        with self.lock:
            if self.running() and self.state != "idle":
                raise Busy("a run is in progress")
            if self.job and self.job["active"]:
                raise Busy("a compile is in progress")
            known = {c["name"]: c for c in configurations()}
            if config not in known:
                raise ValueError("unknown configuration " + config)
            apps = list(benchmarks()) if rebuild else known[config]["missing"]
            self.job = {"config": config, "active": True, "total": len(apps), "done": 0,
                        "failed": [], "log": ""}
            threading.Thread(target=self.compile_all, args=(self.job, compiled, apps), daemon=True).start()

    def compile_all(self, job, compiled, apps):
        env = dict(os.environ)
        v3c = os.path.join(CONFIG, "v3c")
        if os.path.islink(v3c):     # compile.bash needs v3c-<target> on the path
            virgil = os.path.dirname(os.path.join(CONFIG, os.readlink(v3c)))
            env["PATH"] = os.pathsep.join([virgil, os.path.join(virgil, "dev"), env.get("PATH", "")])
        def build(app):
            p = subprocess.run([os.path.join(ROOT, "bin", "compile.bash"), compiled, app], env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               universal_newlines=True, errors="replace")
            with self.lock:
                if "##-fail" in p.stdout or "##-ok" not in p.stdout:
                    job["failed"].append(app)
                    job["log"] = (job["log"] + p.stdout)[-20000:]
                job["done"] += 1
        try:
            # Apps compile independently; use half the cores to keep the machine usable.
            with ThreadPoolExecutor(max(1, (os.cpu_count() or 2) // 2)) as pool:
                list(pool.map(build, apps))
        finally:
            job["active"] = False
            self.advance_later()


def add_config(full_name, flags):
    """Accepts "name" or "target@name", and returns the configuration to build."""
    target, at, name = full_name.rpartition("@")
    targets = sorted({split_config(c["name"])[1] for c in configurations()
                      if NATIVE.match(split_config(c["name"])[1])})
    if target and target not in targets:
        raise ValueError("unknown target %s; expected one of: %s" % (target, ", ".join(targets)))
    if not re.match(r"^[A-Za-z0-9_.-]{1,40}$", name) or name.startswith("."):
        raise ValueError("use letters, digits, '-', '_' and '.' in the name")
    if "\n" in flags or not flags.strip():
        raise ValueError("give the compiler flags on one line")
    try:
        with open(os.path.join(CONFIG, "V3C_OPTS@" + name), "x") as f:
            f.write(flags.strip() + "\n")
    except FileExistsError:
        raise ValueError("a configuration named %s already exists" % name)
    target = target or (targets[0] if targets else "")
    return target + "@" + name if target else None


def run_ids():
    if not os.path.isdir(RESULTS):
        return []
    return sorted((f[:-6] for f in os.listdir(RESULTS) if f.endswith(".jsonl")), reverse=True)


SESSION = Session()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, code, body, kind="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        """Refuses other sites' pages (including via DNS rebinding), since this
        server runs programs."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        origin = self.headers.get("Origin")
        if host in ("localhost", "127.0.0.1") and \
                (not origin or origin == "http://" + self.headers["Host"]):
            return True
        self.reply(403, {"error": "forbidden"})
        return False

    def do_GET(self):
        if not self.local():
            return
        url = urlparse(self.path)
        if url.path == "/":
            self.reply(200, read(INDEX), "text/html")
        elif url.path == "/api/state":
            self.reply(200, {"configs": configurations(), "sizes": SIZES, "runs": run_ids(),
                             "benchmarks": {a: list(s) for a, s in benchmarks().items()},
                             **SESSION.status()})
        elif url.path == "/api/job":
            self.reply(200, SESSION.status())
        elif url.path == "/api/events":
            self.stream(parse_qs(url.query).get("run", [""])[0])
        else:
            self.reply(404, {"error": "not found"})

    def stream(self, run):
        """Follows a run's file. Event ids are file offsets, so a browser that
        reconnects resumes where it left off."""
        if run not in run_ids():
            self.reply(404, {"error": "no such run"})
            return
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        offset = int(self.headers.get("Last-Event-ID") or 0)
        quiet = 0
        try:
            with open(os.path.join(RESULTS, run + ".jsonl"), "rb") as f:
                while True:
                    live = SESSION.running() and SESSION.run_id == run
                    f.seek(offset)
                    data = f.read()
                    data = data[:data.rfind(b"\n") + 1]     # whole lines only
                    if data:
                        offset += len(data)
                        body = b"".join(b"data: " + l + b"\n" for l in data.splitlines())
                        self.wfile.write(b"id: %d\n%s\n" % (offset, body))
                    elif not live:
                        self.wfile.write(b"event: eof\ndata: \n\n")
                        return
                    else:
                        quiet += 1
                        if quiet % 40 == 0:
                            self.wfile.write(b": ping\n\n")     # notices closed tabs
                    self.wfile.flush()
                    time.sleep(0.25)    # batch updates to keep the browser quiet
        except (BrokenPipeError, ConnectionResetError):
            pass

    def configs(self, names):
        """Checks configurations now rather than when their turn comes."""
        names, known = list(dict.fromkeys(names)), {c["name"] for c in configurations() if c["built"]}
        if not names or any(c not in known for c in names):
            raise ValueError("not compiled: " + ", ".join(c for c in names if c not in known))
        return names

    def do_POST(self):
        if not self.local():
            return
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.headers.get("Content-Type") != "application/json":
                raise ValueError("expected JSON")
            q, result = json.loads(body), {}
            if self.path == "/api/run":
                if q["size"] not in SIZES:
                    raise ValueError("bad size")
                known = benchmarks()
                if any(a not in known for a in q["apps"]):
                    raise ValueError("unknown benchmark")
                params = {k: (float if k in ("precision", "budget") else int)(q[k])
                          for k in ("min", "max", "precision", "budget") if q.get(k) is not None}
                result = {"run": SESSION.submit({"into": None, "configs": self.configs(q["configs"]), "params": params,
                                                 "size": q["size"], "apps": list(q["apps"]), "aa": bool(q.get("aa"))})}
            elif self.path == "/api/rerun":
                if q["run"] not in run_ids():
                    raise ValueError("no such run")
                result = {"run": SESSION.submit({"into": q["run"], "configs": self.configs([q["config"]]),
                                                 "keep": [str(c) for c in q["keep"]]})}
            elif self.path == "/api/more":
                SESSION.send({"cmd": "more", "b": str(q["b"]), "n": max(1, min(1000, int(q["n"])))})
            elif self.path == "/api/cancel":
                SESSION.cancel(int(q["index"]), q["config"])
            elif self.path == "/api/stop":
                with SESSION.lock:
                    SESSION.queue.clear()
                SESSION.send({"cmd": "stop"})
            elif self.path == "/api/config":
                result = {"config": add_config(q["name"], q["flags"])}
            elif self.path == "/api/compile":
                SESSION.compile(q["config"], bool(q.get("rebuild")))
            else:
                self.reply(404, {"error": "not found"})
                return
            self.reply(200, result)
        except Busy as e:
            self.reply(409, {"error": str(e)})
        except (ValueError, KeyError, TypeError, OSError) as e:
            self.reply(400, {"error": str(e)})


def cmd_serve(opts):
    server = ThreadingHTTPServer(("127.0.0.1", opts.port), Handler)
    server.daemon_threads = True
    print("http://localhost:%d" % opts.port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SESSION.closing = True
        SESSION.stop_child()


def cmd_list(_):
    print("Configurations (benchmarks built, of which older than the compiler):")
    for c in configurations():
        print("  %-28s %3d built %3d stale  %s" % (c["name"], c["built"], c["stale"], c["flags"]))
    print("Benchmarks:")
    for name, sizes in benchmarks().items():
        print("  %-18s %s" % (name, " ".join(sizes)))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True
    sub.add_parser("list").set_defaults(func=cmd_list)
    p = sub.add_parser("run")
    p.set_defaults(func=cmd_run)
    p.add_argument("size", choices=SIZES)
    p.add_argument("apps", nargs="*")
    p.add_argument("-c", "--configs", required=True, help="comma-separated; the first is the baseline")
    p.add_argument("--min", type=int, default=10, help="fewest rounds per benchmark (default 10)")
    p.add_argument("--max", type=int, default=100, help="most rounds per benchmark (default 100)")
    p.add_argument("--precision", type=float, default=1.0,
                   help="stop when the 99%% interval is within this many percent (default 1)")
    p.add_argument("--budget", type=float, default=10.0, help="seconds per benchmark, after 3 rounds (default 10)")
    p.add_argument("--timeout", type=float, default=120.0, help="seconds for one execution (default 120)")
    p.add_argument("--aa", action="store_true", help="also compare the baseline with itself, as a sanity check")
    p.add_argument("--into", metavar="RUN", help="put the results in a copy of this .jsonl file, in place of "
                   "any it has for the same configurations")
    p.add_argument("--keep", help="with --into, copy only these comma-separated configurations")
    p.add_argument("--out", help="results file, or - for stdout")
    p.add_argument("--control", action="store_true", help="take commands as JSON lines on stdin")
    p = sub.add_parser("serve")
    p.set_defaults(func=cmd_serve)
    p.add_argument("--port", type=int, default=8017)
    p = sub.add_parser("report")
    p.set_defaults(func=cmd_report)
    p.add_argument("run", help="a .jsonl results file")
    p.add_argument("-o", "--output")
    opts = parser.parse_args()
    if opts.command == "run":
        opts.configs = list(dict.fromkeys(c for c in opts.configs.split(",") if c))
        known = {c["name"] for c in configurations()}
        bad = [c for c in opts.configs if c not in known]
        if bad:
            sys.exit("error: cannot run here: %s (see bench.py list)" % ", ".join(bad))
        if len(opts.configs) + opts.aa > MAX_CONFIGS:
            sys.exit("error: at most %d configurations" % MAX_CONFIGS)
    opts.func(opts)


if __name__ == "__main__":
    main()
