// Loads a Virgil program built with bin/compile-web.bash and returns its exports.
// {imports} holds any import components that the program itself declares.
async function loadVirgil(url, imports) {
  let exports = null;
  const text = (ptr, len) => new TextDecoder().decode(new Uint8Array(exports.memory.buffer, ptr, len));
  const web = {
    write(fd, ptr, len) { (fd === 2 ? console.error : console.log)(text(ptr, len)); return len; },
    error(ex, exLen, msg, msgLen) { throw new Error("Virgil " + text(ex, exLen) + (msgLen ? ": " + text(msg, msgLen) : "")); },
    ticks_us() { return Math.round(performance.now() * 1000) | 0; },
  };
  const bytes = await (await fetch(url)).arrayBuffer();
  exports = (await WebAssembly.instantiate(bytes, { web, ...imports })).instance.exports;
  exports.entry(1);
  return exports;
}
