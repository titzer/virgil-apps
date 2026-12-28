# Circuits

Evolves logic circuits that add, multiply, compute parity or select a bit, using
Cartesian Genetic Programming (CGP). There is a benchmark and an animated web demo,
which share the same solver, `Cgp.v3`.

## Benchmark

    bin/compile.bash x86-64-darwin@o3 Circuits
    CONFIGS=x86-64-darwin bin/run.bash test Circuits
    out/x86-64-darwin@o3/Circuits.x86-64-darwin@o3 <function> <seed> <generations> [nodes] [strategy]

For example, `mul3 13 160000` evolves a 3 x 3-bit multiplier. The work depends only on
the arguments, and the output is the same on every target. It lists each improvement,
then the circuit. Almost all time goes to finding active nodes and to 64-bit logic
operations; nothing is allocated during the search.

| Size | Arguments | Outcome |
|---|---|---|
| tiny | `mul2 35 900` | solved, 7 gates |
| small | `add2 16 18000` | solved, 10 gates |
| large | `mul3 13 160000` | solved, 30 gates |
| huge | `mul4 1 400000 400` | not expected to be solved |

The seeds for tiny, small and large were chosen because they reach a correct circuit.

## Web demo

    bin/compile-web.bash Circuits
    python3 -m http.server

Then open http://localhost:8000/apps/Circuits/web/.

## Method

- **Representation:** a fixed number of nodes, each an AND, OR, XOR or NOT of inputs or
  earlier nodes. Nodes that no output depends on are free, and can drift.
- **Search:** (1 + 4) evolution. A mutant replaces the current circuit if it is at least
  as good: fewer wrong bits first, then, once correct, fewer gates.
- **Mutation:** `active` (default) changes random genes until one that matters changes.
  `point` changes 2% of genes. `random` is a baseline that starts afresh every time.
- **Evaluation:** each 64-bit operation evaluates a gate on 64 rows of the truth table.
- **Validation:** `Circuit.check` evaluates the result one row at a time, sharing no
  evaluation code with the search, and compares it to integer arithmetic.

Circuits solved, out of seeds 1 to 12, with 100 nodes:

| Function | Generations | active | point | random |
|---|---|---|---|---|
| add2 | 50,000 | 12 | 9 | 0 |
| add3 | 50,000 | 8 | 2 | 0 |
| mul2 | 50,000 | 12 | 12 | 0 |
| mul3 | 400,000 | 9 | 2 | not run |
| par8 | 20,000 | 11 | 12 | 0 |
| mux2 | 50,000 | 12 | 12 | 0 |

## Limitations

This is a basic CGP. It has no restarts, no crossover, no Pareto search and no
approximate circuits, and is not a reproduction of any published result. "Textbook" gate
counts come from formulas for standard designs, and are not known to be minimal.

Background: J. F. Miller and P. Thomson, "Cartesian Genetic Programming", EuroGP 2000.
