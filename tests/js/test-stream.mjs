// Offline tests for inbox/media_inbox/stream.js. Run from the repository root: node tests/js/test-stream.mjs
// Every value is synthetic. Nothing here opens a connection: the decoder is also run in an empty sandbox
// that has no process, require, fetch or DOM at all.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash, webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import zlib from "node:zlib";

const SCRIPT = fileURLToPath(new URL("../../inbox/media_inbox/stream.js", import.meta.url));
const SOURCE = readFileSync(SCRIPT, "utf8");
const VECTORS = JSON.parse(readFileSync(new URL("../vectors/stream_vectors.json", import.meta.url), "utf8")).vectors;
const TORRENTS = JSON.parse(readFileSync(new URL("../vectors/torrent_link_vectors.json", import.meta.url), "utf8")).vectors;
const GRAMMAR = /^(?:item [0-9]+)?(?:(?:^| )index [0-9]+)?(?: size [0-9]+)?$/;
const HASH = "0123456789abcdef0123456789abcdef01234567";
const OTHER = "89abcdef0123456789abcdef0123456789abcdef";

// What each `selection: hints` vector must give. The numbers were read from the vectors with the
// reference's own helpers (stream_fields.py); every other vector must give the empty string.
const HINTS = {
  "player-aiostreams-json": "index 3 size 1234567890",
  "aiostreams-direct": "index 3",
  "aiostreams-old-form": "index 3",
  "aiostreams-api-route": "index 3",
  "aiostreams-public": "index 3",
  "aiostreams-service-item": "item 424242",
  "inline-json-p2p": "index 5 size 987654321",
  "torrentio-resolve": "index 2",
  "comet-playback": "index 4",
  "local-streaming-server": "index 7",
};

await import(SCRIPT);
const hint = globalThis.streamHint;
const digest = globalThis.streamFilenameDigest;
const HOSTED = "https://aiostreams.elfhosted.com/playback/INVENTED/eyJzZXJ2aWNlSXRlbUlkIjo0Mn0/elfmagic/";
const NAME = "Lantern S03E04.mkv";
const sha = (name) => createHash("sha256").update(name, "utf8").digest("hex");
const times = (name, rounds) => rounds ? times(encodeURIComponent(name), rounds - 1) : name;

const b64url = (bytes) => Buffer.from(bytes).toString("base64url");
const player = (bytes) => "https://web.stremio.com/#/player/" + encodeURIComponent(Buffer.from(bytes).toString("base64"));
const packed = (value, options) => player(zlib.deflateSync(Buffer.from(typeof value === "string" ? value : JSON.stringify(value)), options));
const aio = (info) => `https://aio.test/playback/auth-part/${b64url(JSON.stringify(info))}/tt0000001/file.mkv`;
const resolve = (hash, index) => `https://torrentio.test/resolve/svc/key-part/${hash}/null/${index}/file.mkv`;
const inline = (fields) => `{"infoHash":"${HASH}",${fields}}`;

function random(seed) {  // mulberry32: the same sequence on every run
  return () => {
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

test("every vector gives its hint or the empty string, and nothing forbidden", async () => {
  assert.equal(VECTORS.length, 34);
  const numeric = [];
  for (const vector of VECTORS) {
    const got = await hint(vector.input);
    assert.equal(vector.expect.selection === "hints", vector.id in HINTS, vector.id);
    assert.equal(got, HINTS[vector.id] ?? "", vector.id);
    assert.match(got, GRAMMAR, vector.id);
    // `forbidden` was written for the presence-only viewer, which prints no value at all. The hint carries
    // the item id and the size on purpose, so an all-digit entry is checked as "only as that number".
    for (const secret of vector.forbidden) {
      if (/^[0-9]+$/.test(secret)) {
        numeric.push(vector.id);
        assert.ok(got.split(" ").includes(secret), vector.id);
      } else {
        assert.ok(!got.includes(secret), vector.id);
      }
    }
  }
  assert.deepEqual(numeric, ["aiostreams-service-item", "inline-json-p2p"]);
});

test("a classic script with no Node, network or DOM object decides the same", async () => {
  const sandbox = vm.createContext({ TextDecoder, TextEncoder, crypto: webcrypto });  // what a page has for the digest
  vm.runInContext(SOURCE, sandbox, { filename: "stream.js" });
  for (const name of ["process", "require", "module", "fetch", "XMLHttpRequest", "WebSocket", "document", "navigator"]) {
    assert.equal(vm.runInContext(`typeof ${name}`, sandbox), "undefined", name);
  }
  assert.deepEqual(Object.keys(sandbox).sort(), ["TextDecoder", "TextEncoder", "crypto", "streamFilenameDigest", "streamHint",
                                                 "streamPlayback", "streamTorrent"]);
  for (const vector of TORRENTS) {
    assert.equal(await sandbox.streamTorrent(vector.text), vector.expect, vector.note);
    assert.equal(await sandbox.streamPlayback(vector.text), vector.asks, vector.note);
  }
  for (const vector of VECTORS) {
    assert.equal(await sandbox.streamHint(vector.input), HINTS[vector.id] ?? "", vector.id);
    assert.equal(await sandbox.streamFilenameDigest(vector.input), await digest(vector.input), vector.id);
  }
  assert.equal(await sandbox.streamFilenameDigest(HOSTED + "Am%C3%A9lie%20%E6%98%A0%E7%94%BB%20%F0%9F%8E%AC.mkv"),
               sha("Amélie 映画 🎬.mkv"));
  for (const word of ["fetch", "XMLHttpRequest", "WebSocket", "EventSource", "sendBeacon", "import(", "eval(",
                      "Function(", "localStorage", "sessionStorage", "indexedDB", "console", "document", "location"]) {
    assert.ok(!SOURCE.includes(word), word);
  }
});

test("inflate agrees with zlib for stored, fixed and dynamic blocks", async () => {
  const next = random(20);
  const words = ["north", "wind", "season", "episode", "1080p", "synthetic", "sample", "x265", "the", "of"];
  let cases = 0;
  for (const strategy of [zlib.constants.Z_DEFAULT_STRATEGY, zlib.constants.Z_FIXED, zlib.constants.Z_HUFFMAN_ONLY,
                          zlib.constants.Z_RLE, zlib.constants.Z_FILTERED]) {
    for (const level of [0, 1, 6, 9]) {
      for (const windowBits of [9, 12, 15]) {
        for (const length of [0, 40, 700, 5000, 15000]) {
          let title = "";
          while (title.length < length) {
            title += next() < 0.2 ? String.fromCharCode(33 + Math.floor(next() * 90)) : words[Math.floor(next() * words.length)] + " ";
          }
          const index = Math.floor(next() * 100001), size = 1 + Math.floor(next() * 1e12);
          const link = packed({ name: title.slice(0, length), infoHash: HASH, fileIdx: index, behaviorHints: { videoSize: size } },
                              { strategy, level, windowBits, memLevel: 1 + Math.floor(next() * 9) });
          if (link.length <= 8192) {
            assert.equal(await hint(link), `index ${index} size ${size}`, `${strategy}/${level}/${windowBits}/${length}`);
            cases++;
          }
        }
      }
    }
  }
  assert.ok(cases > 150, String(cases));
});

test("a zlib stream must be whole, exact and within 16 KiB", async () => {
  const good = zlib.deflateSync(Buffer.from(JSON.stringify({ infoHash: HASH, fileIdx: 9 })));
  assert.equal(await hint(player(good)), "index 9");
  const flipped = Buffer.from(good);
  flipped[flipped.length - 1] ^= 1;  // the Adler-32
  const dictionary = Buffer.from(good);
  const flags = (good[1] & 0xc0) | 32;  // FDICT set, and a header check that is right for it
  dictionary[1] = flags + (31 - (((good[0] << 8) | flags) % 31)) % 31;
  assert.equal((((dictionary[0] << 8) | dictionary[1]) % 31) + (dictionary[1] & 32), 32);
  const body = Buffer.from(JSON.stringify({ infoHash: HASH, fileIdx: 9 }));
  for (const [name, bytes] of Object.entries({
    trailing: Buffer.concat([good, Buffer.from([0])]), truncated: good.subarray(0, good.length - 1),
    "no trailer": good.subarray(0, good.length - 4), checksum: flipped, dictionary,
    raw: zlib.deflateRawSync(body), gzip: zlib.gzipSync(body), twice: Buffer.concat([good, good]),
    empty: Buffer.alloc(0), header: Buffer.from([0x78, 0x9c]),
  })) {
    assert.equal(await hint(player(bytes)), "", name);
  }
  const sized = (bytes) => {
    const text = JSON.stringify({ infoHash: HASH, fileIdx: 9, pad: "" });
    return text.replace('""', `"${"p".repeat(bytes - text.length)}"`);
  };
  assert.equal(sized(16384).length, 16384);
  assert.equal(await hint(packed(sized(16384))), "index 9");
  assert.equal(await hint(packed(sized(16385))), "");
  assert.equal(await hint(packed("﻿" + JSON.stringify({ infoHash: HASH, fileIdx: 9 }))), "index 9");
  assert.equal(await hint(player(zlib.deflateSync(Buffer.from([0x7b, 0x22, 0xff, 0x22, 0x3a, 0x31, 0x7d])))), "");  // not UTF-8
});

test("JSON is strict: duplicates, depth, item count, number forms, trailing text", async () => {
  const nest = (levels) => inline(`"fileIdx":1,"x":${"[".repeat(levels)}0${"]".repeat(levels)}`);
  const list = (items) => inline(`"fileIdx":1,"x":[${Array(items).fill(0).join(",")}]`);
  const cases = {
    [inline('"fileIdx":4')]: "index 4",
    [inline('"fileIdx":"4"')]: "index 4",
    [inline('"fileIdx":"0004"')]: "index 4",
    [inline('"fileIdx":0')]: "index 0",
    [inline('"fileIdx":-0')]: "index 0",
    [inline('"fileIdx":100000')]: "index 100000",
    [inline('"fileIdx":100001')]: "",
    [inline('"fileIdx":-1')]: "",
    [inline('"fileIdx":4.0')]: "",
    [inline('"fileIdx":4e0')]: "",
    [inline('"fileIdx":true')]: "",
    [inline('"fileIdx":[4]')]: "",
    [inline('"fileIdx":"4 "')]: "",
    [inline('"fileIdx":"٤"')]: "",                      // a digit, but not an ASCII one
    [inline('"fileIdx":"4","fileIdx":5')]: "",                // duplicate key
    [inline('"fileIdx":4,"infoHash":"' + OTHER + '"')]: "",
    [inline('"fileIdx":4,"behaviorHints":{"videoSize":1,"videoSize":1}')]: "",
    [inline('"fileIdx":null')]: "",
    [inline('"fileIdx":4') + " x"]: "",
    [inline('"fileIdx":4') + inline('"fileIdx":4')]: "",
    [inline('"fileIdx":4,')]: "",
    [inline('"fileIdx":04')]: "",
    [inline('"fileIdx":NaN')]: "",
    [inline('"fileIdx":4,"x":"\\q"')]: "",
    [inline('"fileIdx":4,"x":"\\u00e9\\n"')]: "index 4",
    ['{"__proto__":{"infoHash":"' + HASH + '"},"fileIdx":4}']: "",
    ['{"infoHash":"' + HASH.toUpperCase() + '","fileIdx":4}']: "index 4",
    ['{"infoHash":"' + "abcdefghijklmnopqrstuvwxyz234567" + '","fileIdx":4}']: "index 4",
    ['{"infoHash":"' + HASH.slice(1) + '","fileIdx":4}']: "",
    ['{"infoHash":"' + HASH + '"}']: "",
    ['["infoHash","fileIdx"]']: "",
    [inline('"fileIdx":4,"behaviorHints":{"videoSize":1125899906842624}')]: "index 4 size 1125899906842624",
    [inline('"fileIdx":4,"behaviorHints":{"videoSize":1125899906842625}')]: "index 4",
    [inline('"fileIdx":4,"behaviorHints":{"videoSize":0}')]: "index 4",
    [inline('"fileIdx":4,"behaviorHints":{"videoSize":"12"}')]: "index 4 size 12",
    [inline('"fileIdx":4,"behaviorHints":[1]')]: "index 4",
    [nest(6)]: "index 1",
    [nest(7)]: "",
    [list(253)]: "index 1",
    [list(254)]: "",
  };
  for (const [text, expected] of Object.entries(cases)) assert.equal(await hint(text), expected, text.slice(0, 90));
});

test("base64 is canonical and bounded", async () => {
  const link = (part) => `https://aio.test/playback/auth-part/${part}/tt0000001/file.mkv`;
  const fit = (index, remainder) => {  // JSON padded with spaces until its length is `remainder` modulo 3
    let json = JSON.stringify({ hash: HASH, index });
    while (json.length % 3 !== remainder) json += " ";
    return b64url(json);
  };
  const whole = fit(6, 0), short = fit(61, 1);
  assert.deepEqual([whole.length % 4, short.length % 4], [0, 2]);
  assert.equal(await hint(link(whole)), "index 6");
  assert.equal(await hint(link(short)), "index 61");
  assert.equal(await hint(link(short + "==")), "index 61");
  assert.equal(await hint(link(short + "%3D%3D")), "index 61");
  assert.equal(await hint(link(whole.replaceAll("-", "+").replaceAll("_", "/"))), "index 6");
  assert.equal(await hint(link(short + "=")), "");
  assert.equal(await hint(link(whole + "=")), "");
  assert.equal(await hint(link(whole + "==")), "");
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  const last = alphabet.indexOf(short.at(-1));
  assert.equal(last & 15, 0);
  assert.equal(await hint(link(short.slice(0, -1) + alphabet[last | 1])), "");  // left-over bits set
  assert.equal(await hint(link(whole.slice(0, 8) + "=" + whole.slice(8))), "");
  assert.equal(await hint(link(whole.slice(0, 8) + "." + whole.slice(8))), "");
  assert.equal(await hint(link(whole.slice(0, -3))), "");
});

test("an AIOStreams fileInfo with both index and fileIndex is refused", async () => {
  const cases = {
    [aio({ hash: HASH, index: 2 })]: "index 2",
    [aio({ hash: HASH, fileIndex: 2 })]: "index 2",
    [aio({ hash: HASH, index: 2, fileIndex: 2 })]: "",
    [aio({ hash: HASH, index: 2, fileIndex: 3 })]: "",
    [aio({ hash: HASH, fileIndex: 2, index: null })]: "",
    [aio({ hash: HASH, index: 2, fileIndex: null })]: "",
    [aio({ index: 2, fileIndex: 2, serviceItemId: 77 })]: "",
    // also when a stream object around it carries a pair of its own
    [inline(`"fileIdx":2,"url":"${aio({ hash: HASH, index: 2, fileIndex: 2 })}"`)]: "",
    [packed({ infoHash: HASH, fileIdx: 2, url: aio({ index: 2, fileIndex: 2 }) })]: "",
  };
  for (const [text, expected] of Object.entries(cases)) assert.equal(await hint(text), expected, text.slice(0, 60));
});

test("sources must agree, and a hash and an index must come from one place", async () => {
  const cases = {
    [inline(`"fileIdx":2,"url":"${resolve(HASH, 2)}"`)]: "index 2",
    [inline(`"fileIdx":2,"url":"${resolve(HASH.toUpperCase(), 2)}"`)]: "index 2",
    [inline(`"fileIdx":2,"url":"${resolve(HASH, 3)}"`)]: "",
    [inline(`"fileIdx":2,"url":"${resolve(OTHER, 2)}"`)]: "",
    [inline(`"fileIdx":2,"url":"${resolve("nothash", 2)}"`)]: "",
    [inline(`"url":"${aio({ index: 2 })}"`)]: "",                          // hash here, index there
    [`{"fileIdx":2,"url":"${aio({ hash: HASH })}"}`]: "",
    [`{"url":"${aio({ hash: HASH, index: 2, serviceItemId: 77 })}"}`]: "item 77 index 2",
    [`{"url":"${aio({ serviceItemId: "77" })}","behaviorHints":{"videoSize":5}}`]: "item 77 size 5",
    [`{"url":"${aio({ hash: "nothash", serviceItemId: 77 })}"}`]: "",
    [`{"url":"${aio({ serviceItemId: 1099511627777 })}"}`]: "",
    [`{"url":"${aio({ hash: HASH, fileIndex: 2 })}"}`]: "index 2",
    [`{"url":7}`]: "",
    [`{"url":"${inline('\\"fileIdx\\":2').replaceAll('"', '\\"')}"}`]: "",
    [aio({ hash: HASH, index: 2 })]: "index 2",
    [`https://aio.test/playback/a/b/c/d/e/f`]: "",
    [`https://aio.test/playback/a/b/c`]: "",
    [`https://comet.test/config-part/playback/${HASH}/svc/4/name`]: "",       // four parts after "playback"
    [`https://comet.test/config-part/playback/${HASH}/svc/x/name/tail`]: "",
    [resolve(HASH, 2) + "/more"]: "",
  };
  for (const [text, expected] of Object.entries(cases)) assert.equal(await hint(text), expected, text.slice(0, 90));
});

test("URLs are read as written: no folding, no other host, no address literal", async () => {
  const data = encodeURIComponent(zlib.deflateSync(Buffer.from(JSON.stringify({ infoHash: HASH, fileIdx: 8 }))).toString("base64"));
  const cases = {
    [`https://web.stremio.com/#/player/${data}`]: "index 8",
    [`HTTPS://WEB.STREMIO.COM/#/player/${data}`]: "index 8",
    [`  https://web.stremio.com/#/player/${data}\n`]: "index 8",
    [`https://web.stremio.com/#/player/${data}/tail`]: "index 8",
    [`https://web.stremio.com@other.test/#/player/${data}`]: "",
    [`https://web.stremio.com.other.test/#/player/${data}`]: "",
    [`https://other.test/web.stremio.com/#/player/${data}`]: "",
    [`https://web.stremio.com/#/Player/${data}`]: "",
    [`web.stremio.com/#/player/${data}`]: "",
    [`ftp://web.stremio.com/#/player/${data}`]: "",
    [`http://127.0.0.1:11470/${HASH}/7`]: "index 7",
    [`http://localhost:11470/${HASH}/7`]: "index 7",
    [`http://localhost:011470/${HASH}/7`]: "",
    [`http://127.0.0.1:11470/${HASH}`]: "",
    [`http://127.0.0.1:11471/${HASH}/7`]: "",
    [`http://127.0.0.1:99999/${HASH}/7`]: "",
    [`http://127.0.0.1:x/${HASH}/7`]: "",
    [`https://127.0.0.1:11470/${HASH}/7`]: "",
    [`http://[::1]:11470/${HASH}/7`]: "",
    [`http://127.0.0.2:11470/${HASH}/7`]: "",
    [`https://t.test/%72esolve/svc/key/${HASH}/null/2/f.mkv`]: "index 2",
    [`https://t.test/resolve/svc/key/${HASH}/null/%32/f.mkv`]: "index 2",
    [`https://t.test/resolve/svc/key/${HASH}/null/2%zz/f.mkv`]: "",
    [`https://t.test/x?next=/resolve/svc/key/${HASH}/null/2/f.mkv`]: "",
    [`magnet:?xt=urn:btih:${HASH}&so=2`]: "",
    [`stremio://detail/movie/tt0000001`]: "",
    [`https://t.test/resolve/svc/key/${HASH}/null/2/f\u0007.mkv`]: "",
  };
  for (const [text, expected] of Object.entries(cases)) assert.equal(await hint(text), expected, text.slice(0, 70));
  for (const value of [undefined, null, 7, {}, [], "", "   ", "x".repeat(8193)]) assert.equal(await hint(value), "");
  assert.equal(await hint(inline('"fileIdx":4,"x":"' + "p".repeat(8100) + '"')), "index 4");
  assert.equal(await hint(inline('"fileIdx":4,"x":"' + "p".repeat(8200) + '"')), "");
});

test("mutated input never throws and never gives anything but the fixed form", async () => {
  const next = random(45);
  const letters = '{}[]":,/#?%=&@.-_\\ 0123456789abcdefABCDEFé‮';
  let hints = 0;
  for (let round = 0; round < 3000; round++) {
    let text = VECTORS[Math.floor(next() * VECTORS.length)].input;
    for (let edits = 1 + Math.floor(next() * 3); edits > 0 && text.length; edits--) {
      const at = Math.floor(next() * text.length), kind = next();
      const letter = letters[Math.floor(next() * letters.length)];
      if (kind < 0.35) text = text.slice(0, at) + letter + text.slice(at + 1);
      else if (kind < 0.6) text = text.slice(0, at) + text.slice(at + 1);
      else if (kind < 0.8) text = text.slice(0, at) + letter + text.slice(at);
      else if (kind < 0.9) text = text.slice(0, at);
      else text = text.slice(0, at) + text.slice(at, at + 40) + text.slice(at);
    }
    const got = await hint(text);
    assert.equal(typeof got, "string");
    assert.match(got, GRAMMAR);
    assert.ok(got.length <= 60);
    if (got) hints++;
    assert.match(await digest(text), /^(?:[0-9a-f]{64})?$/);
  }
  assert.ok(hints > 0 && hints < 3000, String(hints));
  let digests = 0;
  for (let round = 0; round < 3000; round++) {  // the hosted link itself, edited once or twice
    let text = HOSTED + times(NAME, 3);
    for (let edits = 1 + Math.floor(next() * 2); edits > 0; edits--) {
      const at = Math.floor(next() * text.length), letter = letters[Math.floor(next() * letters.length)];
      text = next() < 0.5 ? text.slice(0, at) + letter + text.slice(at + 1) : text.slice(0, at) + text.slice(at + 1);
    }
    const got = await digest(text);
    assert.match(got, /^(?:[0-9a-f]{64})?$/);
    assert.match(await hint(text), GRAMMAR);  // with the marker or the host broken, the decoy chunk is read again
    if (got) digests++;
  }
  assert.ok(digests > 0 && digests < 3000, String(digests));
});

test("the final vector gives the digest of its file name, and no other vector gives one", async () => {
  const last = VECTORS.at(-1);
  assert.equal(last.id, "hosted-opaque-video-download");
  assert.equal(last.input, HOSTED + times(NAME, 3));
  assert.equal(await digest(last.input), sha(NAME));
  assert.equal(await digest("  " + last.input + "\n"), sha(NAME));
  assert.equal(await hint(last.input), "");
  for (const vector of VECTORS.slice(0, -1)) assert.equal(await digest(vector.input), "", vector.id);
  for (const other of [undefined, null, 5, {}, [last.input], "", " ", JSON.stringify({ url: last.input }),
                       `"${last.input}"`, last.input + " " + last.input, last.input + "\n" + last.input]) {
    assert.equal(await digest(other), "");
  }
});

test("a file name is decoded to its fixed point in at most four rounds", async () => {
  for (let rounds = 1; rounds <= 4; rounds++) {
    assert.equal(await digest(HOSTED + times(NAME, rounds)), sha(NAME), String(rounds));
  }
  assert.equal(await digest(HOSTED + times(NAME, 5)), "");
  assert.equal(await digest(HOSTED + times("Lantern.mkv", 9)), sha("Lantern.mkv"));   // nothing to decode at all
  assert.equal(await digest(HOSTED + "Lantern%2520S03E04%2Emkv"), sha(NAME));         // mixed depths
  assert.equal(await digest(HOSTED + "Lantern.S03E04.mkv"), sha("Lantern.S03E04.mkv"));
  assert.equal(await digest(HOSTED + "a%3Fb%23c%2Bd%26e.mkv"), sha("a?b#c+d&e.mkv"));  // only as escapes
  assert.equal(await digest(HOSTED + "Lantern+S03E04.mkv"), sha("Lantern+S03E04.mkv")); // a plus is a plus
  for (const bad of ["Lantern%S03E04.mkv", "Lantern%2.mkv", "Lantern%G1.mkv", "Lantern.mkv%", "Lantern%25.mkv",
                     "100%25%20Wolf.mkv", "Lantern%2525zz.mkv", "Lantern%E9.mkv", "Lantern%C3.mkv",
                     "Lantern%ED%A0%80.mkv", "Lantern%F8%88%80%80%80.mkv", "Lantern%C0%AF.mkv"]) {
    assert.equal(await digest(HOSTED + bad), "", bad);
  }
});

test("the digest is of the exact NFC name as UTF-8", async () => {
  const composed = "Am\u00e9lie \u00c5.mkv", decomposed = "Ame\u0301lie A\u030a.mkv";
  assert.notEqual(sha(composed), sha(decomposed));
  for (const name of [composed, decomposed]) assert.equal(await digest(HOSTED + times(name, 1)), sha(composed));
  for (const name of ["Lantern  S03E04.mkv", " Lantern.mkv", "lantern s03e04.mkv", "Lantern S03E04.MKV",
                      "映画 🎬 ｆｕｌｌ.mkv", "Ω.ts", "..mkv", "a.b.c.m2ts"]) {
    assert.equal(await digest(HOSTED + encodeURIComponent(name)), sha(name.normalize("NFC")), name);
  }
  assert.notEqual(await digest(HOSTED + "Lantern%20S03E04.mkv"), await digest(HOSTED + "lantern%20S03E04.mkv"));
});

test("SHA-256 agrees with node:crypto at every length up to 255 bytes", async () => {
  for (let size = 5; size <= 255; size++) {
    const ascii = "x".repeat(size - 4) + ".mkv";
    assert.equal(await digest(HOSTED + ascii), sha(ascii), String(size));
  }
  const next = random(85);
  for (let round = 0; round < 200; round++) {
    let name = "";
    for (let left = 1 + Math.floor(next() * 60); left > 0; left--) {
      name += String.fromCodePoint([0x61, 0xe9, 0x3a9, 0x6620, 0x1f3ac][Math.floor(next() * 5)] + Math.floor(next() * 20));
    }
    name = name.normalize("NFC") + ".webm";
    if (Buffer.byteLength(name) <= 255) assert.equal(await digest(HOSTED + encodeURIComponent(name)), sha(name));
  }
});

test("names are video files of at most 255 bytes without separators or controls", async () => {
  for (const extension of ["mkv", "mp4", "m4v", "mov", "avi", "ts", "m2ts", "webm", "MKV", "Mp4"]) {
    assert.equal(await digest(HOSTED + "a." + extension), sha("a." + extension), extension);
  }
  for (const bad of ["a.srt", "a.exe", "a.mkv.txt", "a.mkv.", "a.mkv%20", "a", "mkv", ".mkv", "amkv", "a.mk", "a.mkvv",
                     "a.nfo", "a.iso", "a.zip", "a.m3u8", "a.mkv%00", "a%00.mkv"]) {
    assert.equal(await digest(HOSTED + bad), "", bad);
  }
  for (const inside of ["%2F", "%5C", "%252F", "%255C", "%2f..%2f", "%00", "%0A", "%0D", "%09", "%1B", "%7F", "%C2%85",
                        "%C2%A0", "%C2%AD", "%E2%80%AE", "%E2%80%8B", "%E2%80%A8", "%E3%80%80", "%EF%BB%BF",
                        "%EF%BF%BE", "%EE%80%80", "%25%32%46"]) {
    assert.equal(await digest(HOSTED + "a" + inside + "b.mkv"), "", inside);
  }
  assert.equal(await digest(HOSTED + "x".repeat(251) + ".mkv"), sha("x".repeat(251) + ".mkv"));
  assert.equal(await digest(HOSTED + "x".repeat(252) + ".mkv"), "");
  const wide = "映".repeat(83) + "ab.mkv";  // 83 * 3 + 6 = 255 bytes
  assert.equal(await digest(HOSTED + encodeURIComponent(wide)), sha(wide));
  assert.equal(await digest(HOSTED + encodeURIComponent("映".repeat(83) + "abc.mkv")), "");
  assert.equal(await digest(HOSTED + "A%CC%8A".repeat(125) + ".mkv"), sha("\u00c5".repeat(125) + ".mkv"));  // 254 once in NFC
  assert.equal(await digest(HOSTED + "A%CC%8A".repeat(126) + ".mkv"), "");                                  // 256 in NFC
});

test("only the exact hosted link is read: scheme, host, path, no query or fragment", async () => {
  const name = "Lantern%20S03E04.mkv", base = "https://aiostreams.elfhosted.com/playback/";
  for (const good of [base + "one/elfmagic/" + name, base + "a/b/c/d/elfmagic/" + name,
                      base + "INVENTED/eyJhIjoxfQ==/elfmagic/" + name, base + "a%20b/c:d~e/elfmagic/" + name]) {
    assert.equal(await digest(good), sha(NAME), good.length.toString());
  }
  for (const bad of [
    "http://aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "HTTPS://aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "https://AIOStreams.elfhosted.com/playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com:443/playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com./playback/one/elfmagic/" + name,
    "https://user@aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com@evil.test/playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com.evil.test/playback/one/elfmagic/" + name,
    "https://evil.test/aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "https://x.aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "https://elfhosted.com/playback/one/elfmagic/" + name,
    "https://aio.test/playback/one/elfmagic/" + name,
    "https:/aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "//aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "aiostreams.elfhosted.com/playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com//playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com/api/playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com/Playback/one/elfmagic/" + name,
    "https://aiostreams.elfhosted.com/playback/elfmagic/" + name,            // no chunk
    base + "/elfmagic/" + name, base + "one//elfmagic/" + name,               // an empty chunk
    base + "one/Elfmagic/" + name, base + "one/elfmagic2/" + name, base + "one/elfmagi/" + name,
    base + "one/%65lfmagic/" + name, base + "one/tt0000001/" + name, base + "one/" + name,
    base + "one/elfmagic/two/elfmagic/" + name, base + "elfmagic/elfmagic/" + name,   // which marker?
    base + "one/elfmagic/sub/" + name, base + "one/elfmagic/" + name + "/", base + "one/elfmagic/",
    base + "one/elfmagic", base + "./elfmagic/" + name, base + "one/../elfmagic/" + name,
    base + "one%2Ftwo/elfmagic/" + name, base + "one%5ctwo/elfmagic/" + name, base + "one%/elfmagic/" + name,
    base + "one%zz/elfmagic/" + name, base + "one two/elfmagic/" + name, base + "one\\two/elfmagic/" + name,
    base + "oné/elfmagic/" + name, base + "one/elfmagic/Lantern S03E04.mkv", base + "one/elfmagic/Lantérn.mkv",
    base + "one/elfmagic/Lantern\\S03E04.mkv", base + "one\\elfmagic\\" + name,
    base + "one/elfmagic/" + name + "?", base + "one/elfmagic/" + name + "?a=1", base + "one/elfmagic/a?b.mkv",
    base + "one/elfmagic/" + name + "#", base + "one/elfmagic/" + name + "#t=1", base + "one/elfmagic/a#b.mkv",
    base + "one?x/elfmagic/" + name, base + "one#x/elfmagic/" + name,
    "https://aiostreams.elfhosted.com/playback/" + "c".repeat(8200) + "/elfmagic/" + name,
    "view-source:" + base + "one/elfmagic/" + name, base + "one/elfmagic/" + name + " extra",
  ]) {
    assert.equal(await digest(bad), "", bad.slice(0, 90));
  }
});

test("streamTorrent and streamPlayback decide the shared cases as the inbox's reader does", async () => {
  assert.ok(TORRENTS.length >= 40);
  for (const vector of TORRENTS) {
    assert.equal(await globalThis.streamTorrent(vector.text), vector.expect, vector.note);
    assert.equal(await globalThis.streamPlayback(vector.text), vector.asks, vector.note);
  }
});

test("streamTorrent takes text within the bound only and never throws", async () => {
  const link = "https://t.example.org/x/" + HASH;
  for (const bad of [undefined, null, 7, {}, [link], "", link + "\n", " " + link, link + "\u0000"]) {
    assert.equal(await globalThis.streamTorrent(bad), "");
    assert.equal(await globalThis.streamPlayback(bad), false);
  }
  const fits = "https://t.example.org/" + "a".repeat(8192 - 63) + "/" + HASH;
  assert.equal(fits.length, 8192);
  assert.equal(await globalThis.streamTorrent(fits), "hash " + HASH);
  assert.equal(await globalThis.streamTorrent(fits.replace("/a", "/aa")), "");
  // What it returns holds the hash, a digest and numbers: never a name, a host or a settings chunk.
  const full = await globalThis.streamTorrent(
    "https://comet.example.org/SETTINGS-CHUNK/playback/" + HASH + "/0/8/1/3?torrent_name=Lantern.S01E03.mkv&name=Lantern");
  assert.equal(full, "hash " + HASH + " name " + sha("Lantern.S01E03.mkv") + " episode 1 3");
  assert.ok(!/Lantern|SETTINGS|comet/.test(full));
});

test("node stream.js reads stdin only and prints the hint and a line feed", () => {
  const run = (input, args = []) => spawnSync(process.execPath, [SCRIPT, ...args], { input, encoding: "utf8", timeout: 20000 });
  for (const vector of VECTORS) {
    const done = run(vector.input);
    assert.deepEqual([done.status, done.stdout, done.stderr], [0, (HINTS[vector.id] ?? "") + "\n", ""], vector.id);
  }
  const good = inline('"fileIdx":4');
  assert.equal(run(good + "\n").stdout, "index 4\n");
  assert.equal(run("").stdout, "\n");
  assert.equal(run(Buffer.concat([Buffer.from(good), Buffer.from([0xff])])).stdout, "\n");        // not UTF-8
  assert.equal(run(good + " ".repeat(8192 * 4)).stdout, "\n");                                    // over the bound
  assert.equal(run(Buffer.alloc(8 * 1024 * 1024, 0x20)).stdout, "\n");
  for (const rounds of [1, 2, 3]) {  // a hosted link prints neither its file name nor the digest of it
    const done = run(HOSTED + times(NAME, rounds));
    assert.deepEqual([done.status, done.stdout, done.stderr], [0, "\n", ""]);
    assert.ok(!(done.stdout + done.stderr).includes(sha(NAME)) && !/Lantern|[0-9a-f]{64}/.test(done.stdout + done.stderr));
  }
  assert.ok(!SOURCE.slice(SOURCE.indexOf("require.main === module")).includes("streamFilenameDigest"));
  const argument = run("", [good]);
  assert.deepEqual([argument.status, argument.stdout], [2, ""]);
  assert.ok(!argument.stderr.includes(HASH));
});
