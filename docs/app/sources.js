// Byte sources for the radio engine: the programming cable (Web Serial) and test radios.
// Each offers write(Uint8Array) -> Promise, read(n, timeoutMs) -> Promise<Uint8Array>, reset().
"use strict";

class ByteQueue {
  constructor() { this.buf = []; this.waiters = []; }
  push(bytes) { for (const b of bytes) this.buf.push(b); this.waiters = this.waiters.filter(w => !w.check()); }
  read(n, timeoutMs) {
    return new Promise(resolve => {
      let timer;
      const take = () => resolve(new Uint8Array(this.buf.splice(0, Math.min(n, this.buf.length))));
      const w = {check: () => { if (this.buf.length >= n) { clearTimeout(timer); take(); return true; } return false; }};
      if (w.check()) return;
      timer = setTimeout(() => { this.waiters = this.waiters.filter(x => x !== w); take(); }, timeoutMs);
      this.waiters.push(w);
    });
  }
  clear() { this.buf = []; }
}

// The real programming cable, through Chrome/Edge's Web Serial.
class CableSource {
  constructor(port) { this.port = port; this.q = new ByteQueue(); this.label = "radio"; this.baud = 0; }
  async open(baud) {
    if (this.baud === baud) return;
    await this.close();
    await this.port.open({baudRate: baud, dataBits: 8, stopBits: 1, parity: "none", bufferSize: 4096});
    try { await this.port.setSignals({dataTerminalReady: true, requestToSend: true}); } catch (e) { /* some cables don't */ }
    this.baud = baud;
    this.writer = this.port.writable.getWriter();
    this.reader = this.port.readable.getReader();
    (async () => {
      try { for (;;) { const {value, done} = await this.reader.read(); if (done) break; if (value) this.q.push(value); } }
      catch (e) { /* cable unplugged or closed */ }
    })();
  }
  async close() {
    if (!this.baud) return;
    try { await this.reader.cancel(); } catch (e) {}
    try { this.reader.releaseLock(); } catch (e) {}
    try { this.writer.releaseLock(); } catch (e) {}
    try { await this.port.close(); } catch (e) {}
    this.baud = 0;
  }
  write(bytes) { return this.writer.write(bytes); }
  read(n, ms) { return this.q.read(n, ms); }
  reset() { this.q.clear(); }
}

// Test radios: they answer exactly like the real ones, from a saved image. Only used with ?test.
class SimUV5R {
  constructor(img) {
    this.q = new ByteQueue(); this.label = "test UV-5R"; this.kind = "Baofeng_UV-5R";
    this.ident = img.slice(0, 8);
    this.mem = new Uint8Array(0x2000).fill(0xFF);
    this.mem.set(img.slice(8, 8 + 0x1800), 0);
    this.mem.set(img.slice(8 + 0x1800, 8 + 0x1800 + 0x140), 0x1EC0);
    this.reset();
  }
  async open() {}
  reset() { this.state = "magic"; this.inbuf = []; this.q.clear(); }
  read(n, ms) { return this.q.read(n, ms); }
  later(bytes, ms) { setTimeout(() => this.q.push(bytes), ms || 3); }
  write(bytes) { for (const b of bytes) this.inbuf.push(b); this.process(); return Promise.resolve(); }
  process() {
    const b = this.inbuf;
    for (;;) {
      if (this.state === "magic") { if (b.length < 7) return; b.splice(0, 7); this.state = "ident"; this.later([0x06]); continue; }
      if (this.state === "ident") { if (!b.length) return; if (b.shift() === 0x02) { this.later([...this.ident]); this.state = "blocks"; } continue; }
      if (!b.length) return;
      const c = b[0];
      if (c === 0x06) { b.shift(); this.later([0x06]); continue; }
      if (c === 0x53) { if (b.length < 4) return; const [, hi, lo, size] = b.splice(0, 4), a = (hi << 8) | lo;
        this.later([0x58, hi, lo, size, ...this.mem.slice(a, a + size)], 4); continue; }
      if (c === 0x58) { if (b.length < 4 || b.length < 4 + b[3]) return; const [, hi, lo, size] = b.splice(0, 4), data = b.splice(0, size);
        this.mem.set(data, (hi << 8) | lo); this.later([0x06], 4); continue; }
      b.shift();
    }
  }
}

class SimBTech {                       // BTECH UV-50X2 (1st generation)
  constructor(img) {
    this.q = new ByteQueue(); this.label = "test UV-50X2"; this.kind = "BTECH_UV-50X2";
    this.mem = new Uint8Array(0x4000).fill(0xFF);
    this.mem.set(img.slice(0, 0x4000), 0);
    this.reset();
  }
  async open() {}
  reset() { this.state = "magic"; this.inbuf = []; this.q.clear(); }
  read(n, ms) { return this.q.read(n, ms); }
  later(bytes, ms) { setTimeout(() => this.q.push(bytes), ms || 3); }
  write(bytes) { for (const b of bytes) this.inbuf.push(b); this.process(); return Promise.resolve(); }
  process() {
    const b = this.inbuf;
    for (;;) {
      if (this.state === "magic") {
        if (b.length < 8) return;
        b.splice(0, 8); this.state = "frames";
        const ident = new Uint8Array(50); ident[0] = 0x06; ident.set([...new TextEncoder().encode("UC2M12")], 1);
        this.later([...ident], 5); continue;
      }
      if (b.length < 5) return;            // 06 cmd addrHi addrLo size [data]
      if (b[0] !== 0x06) { b.shift(); continue; }
      const cmd = b[1], hi = b[2], lo = b[3], size = b[4], a = (hi << 8) | lo;
      if (cmd === 0x53) { b.splice(0, 5); this.later([0x06, 0x58, hi, lo, size, ...this.mem.slice(a, a + size)], 4); continue; }
      if (cmd === 0x58) { if (b.length < 5 + size) return; b.splice(0, 5); this.mem.set(b.splice(0, size), a); this.later([0x06], 3); continue; }
      b.shift();
    }
  }
}

window.RESources = {ByteQueue, CableSource, SimUV5R, SimBTech};
