// Local decoder for a pasted stream link. One file for the page (a classic script) and
// for Node 22+ (`node stream.js < link`, stdin only). It follows the reference decoder
// tests/reference/stream_fields.py and the vectors in tests/vectors/stream_vectors.json, and is stricter
// wherever the two could differ. It opens no connection and stores or logs nothing.
//
// globalThis.streamHint(text) resolves to a fixed-form string built from numbers only:
//     [item <service item id>] [index <file index>] [size <bytes>]
// "index" is given when one source carries a valid torrent hash together with a file index, "item" when an
// AIOStreams link names a provider item, "size" only beside one of those. The string is empty when the link
// is opaque, invalid, unknown or ambiguous: pick the file by hand. No credential, hash, filename, URL or
// any other text from the input is ever returned, and the function never throws.
//
// globalThis.streamFilenameDigest(text) resolves to the SHA-256, as 64 lowercase hex
// digits, of the file name in one exact kind of link, or to the empty string:
//     https://aiostreams.elfhosted.com/playback/<opaque chunk>/.../elfmagic/<filename>
// The link is taken as written: that scheme and host in lower case, no port, user, query or fragment,
// ASCII only, at least one chunk. The file name is percent-decoded until no escape is left, four times at
// most, put in NFC and hashed as UTF-8. It must end in a video extension and fit 255 bytes, and must hold
// no "/", "\", control or format character. A "%" that is not an escape, bytes that are not UTF-8, a
// second "elfmagic", a "." or ".." chunk and an escaped separator in a chunk are all refused. Only the
// digest leaves the function: the page compares it with digests of names it already has. The command line
// below never calls it, so neither a name nor a digest is ever printed. Requires Web Crypto in a secure context.
//
// globalThis.streamTorrent(text) resolves to what a stream add-on's playback link, or the address its
// host redirects to, says about the torrent it plays, as a fixed-form string, or to the empty string:
//     hash <40 lower-case hex digits> [name <SHA-256 of the file name>] [episode <season> <episode>]
// The hash is the one path segment of 40 hex digits; a text with none, or with two that differ, gives
// the empty string. "name" is given when exactly one query value or last path segment is a video file
// name, "episode" when the path holds one "s<season>e<episode>" segment or ends, after "playback" and
// the hash, in service, file index, season and episode. It decides exactly as the inbox's own reader
// (inbox/media_inbox/addon.py); tests/vectors/torrent_link_vectors.json holds the cases for both. The
// text is never requested, stored or logged here. globalThis.streamPlayback(text) resolves to true for
// an https link with a "playback" path segment: the one kind of link whose host a client may ask, once
// and without following the answer, where it redirects to.
//
// Stricter than the reference: duplicate JSON keys, non-ASCII digits, non-canonical base64, an invalid
// hash, index or item anywhere, a hash and an index from different places, two sources that disagree, and
// an AIOStreams fileInfo that holds both "index" and "fileIndex" all give the empty string. Inflate and JSON parsing are done here, with fixed bounds, so the page and
// Node decide alike.
(function () {
  "use strict";

  const MAX_INPUT = 8192;          // characters of the pasted line
  const MAX_DECODED = 16 * 1024;   // bytes after base64 and zlib
  const MAX_DEPTH = 8;
  const MAX_ITEMS = 256;
  const HASH = /^(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})$/;
  const B64 = /^([A-Za-z0-9+/_-]+)(={0,2})$/;
  const UNPRINTABLE = /[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}]|(?! )\p{Zs}/u;
  const INVALID = Symbol("invalid");
  const ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  const ESCAPES = new Map([['"', '"'], ["\\", "\\"], ["/", "/"], ["b", "\b"], ["f", "\f"], ["n", "\n"],
                           ["r", "\r"], ["t", "\t"]]);
  const LENGTH_BASE = [3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115,
                       131, 163, 195, 227, 258];
  const LENGTH_EXTRA = [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0];
  const DISTANCE_BASE = [1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193, 257, 385, 513, 769, 1025,
                         1537, 2049, 3073, 4097, 6145, 8193, 12289, 16385, 24577];
  const DISTANCE_EXTRA = [0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12,
                          12, 13, 13];
  const ORDER = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15];

  const VIDEO = /^[^]+\.(?:mkv|mp4|m4v|mov|avi|ts|m2ts|webm)$/i;  // inventory.py's list, and a name before it
  // Printable ASCII without "/", "?", "#" and "\\": chunks, then the marker, then one file name.
  const HOSTED = "https://aiostreams.elfhosted.com/playback/";
  const LOOSE_PERCENT = /%(?![0-9A-Fa-f]{2})/;

  class Reject extends Error {}  // fail closed; the message is a fixed code, never data
  const reject = (code) => { throw new Reject(code); };

  function unquote(text) {
    if (!text.includes("%")) return text;
    try {
      return decodeURIComponent(text);
    } catch {
      return text;  // a malformed escape stays as written, so it matches nothing
    }
  }

  function base64(text) {
    text = unquote(text);
    const match = text.length <= MAX_INPUT ? B64.exec(text) : null;
    if (!match) reject("base64");
    const body = match[1].replace(/-/g, "+").replace(/_/g, "/");
    const tail = body.length % 4;
    if (tail === 1 || (match[2] && match[2].length !== (4 - tail) % 4)) reject("base64");
    const out = new Uint8Array(Math.floor(body.length * 3 / 4));
    let bits = 0, held = 0, used = 0;
    for (const letter of body) {
      bits = (bits << 6) | ALPHABET.indexOf(letter);
      held += 6;
      if (held >= 8) {
        held -= 8;
        out[used++] = (bits >> held) & 255;
      }
    }
    if (bits & ((1 << held) - 1)) reject("base64");  // left-over bits must be zero
    return out;
  }

  // A canonical Huffman code from code lengths (after zlib's puff.c). `left` is the unused code space.
  function huffman(lengths) {
    const count = new Uint16Array(16), offset = new Uint16Array(16), symbol = new Uint16Array(lengths.length);
    for (const length of lengths) count[length]++;
    let left = 1;
    for (let length = 1; length <= 15; length++) {
      left = (left << 1) - count[length];
      if (left < 0) reject("zlib");
    }
    for (let length = 1; length < 15; length++) offset[length + 1] = offset[length] + count[length];
    for (let value = 0; value < lengths.length; value++) {
      if (lengths[value]) symbol[offset[lengths[value]]++] = value;
    }
    return { count, symbol, left, used: lengths.length - count[0] };
  }

  // One whole zlib stream (RFC 1950 and 1951) of at most MAX_DECODED bytes: checked header, every block,
  // the Adler-32, and not one byte before the end or after it.
  function inflate(data) {
    if (data.length < 6 || (data[0] & 15) !== 8 || data[0] >> 4 > 7 || ((data[0] << 8) | data[1]) % 31
        || data[1] & 32) reject("zlib");
    const out = new Uint8Array(MAX_DECODED);
    let at = 2, held = 0, count = 0, size = 0;

    const bits = (need) => {
      let value = held;
      while (count < need) {
        if (at >= data.length) reject("zlib");
        value |= data[at++] << count;
        count += 8;
      }
      held = value >>> need;
      count -= need;
      return value & ((1 << need) - 1);
    };
    const decode = (table) => {
      let code = 0, first = 0, index = 0;
      for (let length = 1; length <= 15; length++) {
        code |= bits(1);
        const here = table.count[length];
        if (code - here < first) return table.symbol[index + code - first];
        index += here;
        first = (first + here) << 1;
        code <<= 1;
      }
      return reject("zlib");
    };
    const put = (byte) => {
      if (size >= MAX_DECODED) reject("oversize");
      out[size++] = byte;
    };
    const block = (literals, distances) => {
      for (;;) {
        let value = decode(literals);
        if (value < 256) {
          put(value);
        } else if (value === 256) {
          return;
        } else {
          value -= 257;
          if (value >= 29) reject("zlib");
          let length = LENGTH_BASE[value] + bits(LENGTH_EXTRA[value]);
          const where = decode(distances);
          if (where >= 30) reject("zlib");
          const back = DISTANCE_BASE[where] + bits(DISTANCE_EXTRA[where]);
          if (back > size) reject("zlib");
          while (length--) put(out[size - back]);
        }
      }
    };

    for (let last = 0; !last;) {
      last = bits(1);
      const kind = bits(2);
      if (kind === 0) {
        held = count = 0;
        if (at + 4 > data.length) reject("zlib");
        const length = data[at] | (data[at + 1] << 8);
        if ((length ^ 0xffff) !== (data[at + 2] | (data[at + 3] << 8))) reject("zlib");
        at += 4;
        if (at + length > data.length) reject("zlib");
        for (let i = 0; i < length; i++) put(data[at++]);
      } else if (kind === 1) {
        const lengths = new Uint8Array(288);
        lengths.fill(8, 0, 144).fill(9, 144, 256).fill(7, 256, 280).fill(8, 280);
        block(huffman(lengths), huffman(new Uint8Array(30).fill(5)));
      } else if (kind === 2) {
        const literals = bits(5) + 257, distances = bits(5) + 1, codes = bits(4) + 4;
        if (literals > 286 || distances > 30) reject("zlib");
        const lengths = new Uint8Array(19);
        for (let i = 0; i < codes; i++) lengths[ORDER[i]] = bits(3);
        const meta = huffman(lengths);
        if (meta.left) reject("zlib");
        const all = new Uint8Array(literals + distances);
        for (let i = 0; i < all.length;) {
          const value = decode(meta);
          if (value < 16) {
            all[i++] = value;
            continue;
          }
          let repeat, fill = 0;
          if (value === 16) {
            if (!i) reject("zlib");
            fill = all[i - 1];
            repeat = 3 + bits(2);
          } else {
            repeat = value === 17 ? 3 + bits(3) : 11 + bits(7);
          }
          if (i + repeat > all.length) reject("zlib");
          while (repeat--) all[i++] = fill;
        }
        if (!all[256]) reject("zlib");
        const tables = [huffman(all.subarray(0, literals)), huffman(all.subarray(literals))];
        for (const table of tables) {
          if (table.left && table.used !== table.count[1]) reject("zlib");  // incomplete only as one 1-bit code
        }
        block(tables[0], tables[1]);
      } else {
        reject("zlib");
      }
    }
    if (at + 4 !== data.length) reject("zlib");  // truncated, or bytes after the end
    let a = 1, b = 0;
    for (let i = 0; i < size; i++) {
      a = (a + out[i]) % 65521;
      b = (b + a) % 65521;
    }
    if ((((b << 16) | a) >>> 0) !== (((data[at] << 24) | (data[at + 1] << 16) | (data[at + 2] << 8) | data[at + 3]) >>> 0)) {
      reject("zlib");
    }
    return out.subarray(0, size);
  }

  // Strict JSON (RFC 8259) into Map, Array, string, number, boolean or null. The top value is an object;
  // depth, item count and duplicate keys are bounded while reading. A number that is not a plain integer
  // becomes NaN, so 2.0 or 1e3 can never pass for an index.
  function parse(text) {
    if (text.length > MAX_DECODED) reject("oversize");
    let at = 0, items = 0;
    const space = () => {
      while (text[at] === " " || text[at] === "\t" || text[at] === "\n" || text[at] === "\r") at++;
    };
    const string = () => {
      let out = "";
      at++;
      for (;;) {
        const letter = text[at++];
        if (letter === undefined || letter < " ") reject("json");
        if (letter === '"') return out;
        if (letter !== "\\") {
          out += letter;
          continue;
        }
        const escape = text[at++];
        if (escape === "u") {
          const hex = text.slice(at, at + 4);
          if (!/^[0-9a-fA-F]{4}$/.test(hex)) reject("json");
          out += String.fromCharCode(parseInt(hex, 16));
          at += 4;
        } else if (ESCAPES.has(escape)) {
          out += ESCAPES.get(escape);
        } else {
          reject("json");
        }
      }
    };
    const child = (depth) => {
      if (++items > MAX_ITEMS) reject("oversize");
      return value(depth + 1);
    };
    const value = (depth) => {
      if (depth > MAX_DEPTH) reject("depth");
      space();
      const letter = text[at];
      if (letter === "{") {
        const object = new Map();
        at++;
        space();
        if (text[at] === "}") {
          at++;
          return object;
        }
        for (;;) {
          space();
          if (text[at] !== '"') reject("json");
          const key = string();
          if (object.has(key)) reject("duplicate");
          space();
          if (text[at++] !== ":") reject("json");
          object.set(key, child(depth));
          space();
          const next = text[at++];
          if (next === "}") return object;
          if (next !== ",") reject("json");
        }
      }
      if (letter === "[") {
        const list = [];
        at++;
        space();
        if (text[at] === "]") {
          at++;
          return list;
        }
        for (;;) {
          list.push(child(depth));
          space();
          const next = text[at++];
          if (next === "]") return list;
          if (next !== ",") reject("json");
        }
      }
      if (letter === '"') return string();
      for (const [word, constant] of [["true", true], ["false", false], ["null", null]]) {
        if (text.startsWith(word, at)) {
          at += word.length;
          return constant;
        }
      }
      const number = /-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?/y;
      number.lastIndex = at;
      const found = number.exec(text);
      if (!found) reject("json");
      at = number.lastIndex;
      const whole = found[1] || found[2] ? NaN : Number(found[0]);
      return Number.isSafeInteger(whole) ? whole : NaN;
    };
    const top = value(1);
    space();
    if (at !== text.length || !(top instanceof Map)) reject("json");
    return top;
  }

  function utf8(bytes) {
    try {
      return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    } catch {
      return reject("json");
    }
  }

  // Field readers: undefined when absent, INVALID when present in another form, otherwise the value.
  function hash(value) {
    if (value === undefined || value === null) return undefined;
    return typeof value === "string" && HASH.test(value) ? value.toLowerCase() : INVALID;
  }

  function integer(value, low, high) {
    if (value === undefined || value === null) return undefined;
    if (typeof value === "string" && /^[0-9]+$/.test(value)) value = Number(value);
    return typeof value === "number" && Number.isInteger(value) && value >= low && value <= high ? value : INVALID;
  }

  // Python's urlsplit, as far as it is used: nothing is normalised or resolved.
  function split(text) {
    let scheme = "", netloc = "", fragment = "", rest = text;
    const colon = rest.indexOf(":");
    if (colon > 0 && /^[A-Za-z][A-Za-z0-9+.-]*$/.test(rest.slice(0, colon))) {
      scheme = rest.slice(0, colon).toLowerCase();
      rest = rest.slice(colon + 1);
    }
    if (rest.startsWith("//")) {
      const end = rest.slice(2).search(/[/?#]/);
      netloc = end < 0 ? rest.slice(2) : rest.slice(2, 2 + end);
      rest = end < 0 ? "" : rest.slice(2 + end);
      if (/[^\x21-\x7e]|[[\]]/.test(netloc)) reject("url");  // no address literals, nothing a browser would fold
    }
    let cut = rest.indexOf("#");
    if (cut >= 0) {
      fragment = rest.slice(cut + 1);
      rest = rest.slice(0, cut);
    }
    cut = rest.indexOf("?");
    if (cut >= 0) rest = rest.slice(0, cut);
    const info = netloc.slice(netloc.lastIndexOf("@") + 1);
    cut = info.indexOf(":");
    return { scheme, fragment, path: rest, host: (cut < 0 ? info : info.slice(0, cut)).toLowerCase(),
             port: cut < 0 ? "" : info.slice(cut + 1) };
  }

  // A Stremio stream object: its own fields, then those of its URL (one level only).
  function stream(object, depth) {
    const hints = object.get("behaviorHints") instanceof Map ? object.get("behaviorHints") : new Map();
    const sources = [{ hash: hash(object.get("infoHash")), index: integer(object.get("fileIdx"), 0, 100000) }];
    const url = object.get("url");
    if (url !== undefined && url !== null) {
      if (typeof url !== "string") reject("json");
      sources.push(...locate(url, depth + 1).sources);
    }
    return { sources, size: integer(hints.get("videoSize"), 1, 2 ** 50) };
  }

  // AIOStreams /playback/<auth>[/<fallback>]/<fileInfo>/<metadataId>/<filename>: only fileInfo is read.
  function playback(rest) {
    if (rest.length !== 4 && rest.length !== 5) reject("shape");
    let decoded;
    try {
      decoded = parse(utf8(base64(rest[rest.length - 3])));
    } catch (error) {
      if (!(error instanceof Reject)) throw error;
      return {};  // an opaque cache key: nothing to read offline
    }
    if (decoded.has("index") && decoded.has("fileIndex")) reject("ambiguous");  // two names for one field
    return { hash: hash(decoded.get("hash")),
             index: integer(decoded.has("index") ? decoded.get("index") : decoded.get("fileIndex"), 0, 100000),
             item: integer(decoded.get("serviceItemId"), 0, 2 ** 40) };
  }

  // The sources of hints in one pasted value, in the reference's order of shapes.
  function locate(text, depth) {
    if (depth > 1) reject("nested");
    if (text.startsWith("{")) {
      if (depth) reject("nested");
      return stream(parse(text), depth);
    }
    const url = split(text);
    if (url.scheme === "magnet" || url.scheme === "stremio") return { sources: [] };  // never a file index
    if (url.scheme !== "http" && url.scheme !== "https") reject("scheme");
    const parts = url.path.split("/").slice(1).map(unquote);

    if (url.host === "web.stremio.com" && url.fragment.startsWith("/player/")) {
      if (depth) reject("nested");
      return stream(parse(utf8(inflate(base64(url.fragment.slice(8).split("/")[0])))), depth);
    }
    if (url.scheme === "http" && (url.host === "127.0.0.1" || url.host === "localhost") && url.port) {
      if (!/^[0-9]{1,5}$/.test(url.port) || Number(url.port) > 65535) reject("url");
      if (Number(url.port) === 11470) {  // the local streaming server: /<hash>/<index>
        return { sources: [{ hash: hash(parts[0]), index: integer(parts[1], 0, 100000) }] };
      }
    }
    if (url.host === "aiostreams.elfhosted.com" && parts[0] === "playback" &&
        parts.length >= 4 && parts.at(-2) === "elfmagic") return {sources: []};
    let at = parts.indexOf("resolve");
    if (at >= 0) {  // Torrentio /resolve/<service>/<key>/<hash>/<entry>/<index>/<filename>
      const rest = parts.slice(at + 1);
      if (rest.length !== 6) reject("shape");
      return { sources: [{ hash: hash(rest[2]), index: integer(rest[4], 0, 100000) }] };
    }
    at = parts.indexOf("playback");
    if (at >= 0) {
      const rest = parts.slice(at + 1);
      if (rest.length && HASH.test(rest[0]) && at >= 1) {  // Comet /<config>/playback/<hash>/<svc>/<index>/...
        if (rest.length !== 5) reject("shape");
        return { sources: [{ hash: hash(rest[0]), index: integer(rest[2], 0, 100000) }] };
      }
      return { sources: [playback(rest)] };
    }
    return { sources: [] };  // a proxy link or an unknown URL
  }

  function describe(found) {
    const seen = { hash: new Set(), index: new Set(), item: new Set() };
    let pair;
    for (const source of found.sources) {
      for (const key of Object.keys(seen)) {
        if (source[key] === INVALID) return "";
        if (source[key] !== undefined) seen[key].add(source[key]);
      }
      if (source.hash !== undefined && source.index !== undefined) pair = source;
    }
    if (seen.hash.size > 1 || seen.index.size > 1 || seen.item.size > 1) return "";  // two sources disagree
    const words = [];
    for (const item of seen.item) words.push("item " + item);
    if (pair) words.push("index " + pair.index);
    if (words.length && typeof found.size === "number") words.push("size " + found.size);
    return words.join(" ");
  }

  // The file name of a hosted link, decoded to its fixed point and normalised; anything doubtful is refused.
  function basename(raw) {
    let name = raw;
    for (let round = 0; name.includes("%"); round++) {
      if (round === 4 || LOOSE_PERCENT.test(name)) reject("percent");
      try {
        name = decodeURIComponent(name);
      } catch {
        reject("percent");  // escapes that are not UTF-8
      }
    }
    name = name.normalize("NFC");
    if (UNPRINTABLE.test(name) || /[/\\]/.test(name) || !VIDEO.test(name)) reject("name");
    return name;
  }

  globalThis.streamFilenameDigest = async function (text) {
    try {
      if (typeof text !== "string") return "";
      text = text.trim();
      if (!text || text.length > MAX_INPUT || UNPRINTABLE.test(text)) return "";
      if (!text.startsWith(HOSTED) || /[^\x21-\x7e]|[?#\\]/.test(text)) return "";
      const chunks = text.slice(HOSTED.length).split("/");
      const leaf = chunks.pop();
      if (chunks.pop() !== "elfmagic" || !chunks.length) return "";
      for (const chunk of chunks) {
        if (!chunk || chunk === "." || chunk === ".." || chunk === "elfmagic" || LOOSE_PERCENT.test(chunk) ||
            /%(?:2f|5c)/i.test(chunk)) return "";
      }
      const bytes = new TextEncoder().encode(basename(leaf));
      if (bytes.length > 255) return "";
      const digest = await crypto.subtle.digest("SHA-256", bytes);
      return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
    } catch {
      return "";  // fail closed, with nothing that could hold data
    }
  };

  // Python's unquote(errors="strict") on ASCII text: escapes become bytes, the bytes must be UTF-8, and
  // a "%" that starts no escape stays as written.
  function decoded(text) {
    return text.replace(/(?:%[0-9A-Fa-f]{2})+/g, run =>
      new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(run.slice(1).split("%"), hex => parseInt(hex, 16))));
  }

  // The parts of a link the torrent reader uses, as Python's urlsplit and parse_qsl give them.
  function pieces(text) {
    if (typeof text !== "string" || !text || text.length > MAX_INPUT || /[^\x21-\x7e]/.test(text)) return null;
    let query = text.split("#")[0];
    query = query.includes("?") ? query.slice(query.indexOf("?") + 1) : "";
    // An http(s) address with a host, or a redirect address relative to its host; it is only read.
    if (text.startsWith("//") || !(text.startsWith("/") || /^https?:\/\/[^/?#]/i.test(text))) return null;
    const fields = query ? query.split("&") : [];
    if (fields.length > 32) return null;
    const values = [];
    for (const field of fields) {
      const cut = field.indexOf("=");
      if (cut < 0 || cut === field.length - 1) continue;  // no value: skipped unread, like a blank one
      decoded(field.slice(0, cut).replace(/\+/g, " "));
      values.push(decoded(field.slice(cut + 1).replace(/\+/g, " ")));
    }
    const url = split(text);
    return { url, values, segments: url.path.split("/").slice(1).map(decoded) };
  }

  async function sha256(text) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
    return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  }

  globalThis.streamTorrent = async function (text) {
    try {
      const found = pieces(text);
      if (!found) return "";
      const { values, segments } = found;
      const hashes = new Set(segments.filter(part => /^[0-9A-Fa-f]{40}$/.test(part)).map(part => part.toLowerCase()));
      if (hashes.size !== 1) return "";
      const names = new Set();
      for (const value of values.concat(segments.slice(-1))) {
        const name = value.normalize("NFC");
        const size = new TextEncoder().encode(name).length;
        if (size && size <= 255 && !UNPRINTABLE.test(name) && !/[/\\]/.test(name) && VIDEO.test(name))
          names.add(await sha256(name));
      }
      const episodes = new Set();
      const numbered = (season, number) => {
        if (Number(season) <= 99 && Number(number) >= 1 && Number(number) <= 999)
          episodes.add(Number(season) + " " + Number(number));
      };
      for (const part of segments) {
        const match = /^s([0-9]{1,2})e([0-9]{1,3})$/i.exec(part);
        if (match) numbered(match[1], match[2]);
      }
      const at = segments.map((part, i) => part.toLowerCase() === "playback" ? i : -1).filter(i => i >= 0);
      const tail = at.length === 1 ? segments.slice(at[0] + 1) : [];
      if (tail.length === 5 && /^[0-9A-Fa-f]{40}$/.test(tail[0]) && /^[0-9]{1,2}$/.test(tail[3]) &&
          /^[0-9]{1,3}$/.test(tail[4])) numbered(tail[3], tail[4]);
      const words = ["hash " + [...hashes][0]];
      if (names.size === 1) words.push("name " + [...names][0]);
      if (episodes.size === 1) words.push("episode " + [...episodes][0]);
      const hint = words.join(" ");
      return /^hash [0-9a-f]{40}(?: name [0-9a-f]{64})?(?: episode [0-9]{1,2} [0-9]{1,3})?$/.test(hint) ? hint : "";
    } catch {
      return "";  // fail closed, with nothing that could hold data
    }
  };

  globalThis.streamPlayback = async function (text) {
    try {
      const found = pieces(text);
      return Boolean(found) && found.url.scheme === "https" && /^https:\/\/[^/?#@]+(?:[/?#]|$)/i.test(text) &&
        found.segments.some(part => part.toLowerCase() === "playback");
    } catch {
      return false;
    }
  };

  globalThis.streamHint = async function (text) {
    try {
      if (typeof text !== "string") return "";
      text = text.trim();
      if (!text || text.length > MAX_INPUT || UNPRINTABLE.test(text)) return "";
      const hint = describe(locate(text, 0));
      return /^(?:(?:item|index|size) [0-9]{1,16}(?: |$))+$/.test(hint) ? hint : "";
    } catch {
      return "";  // fail closed, with nothing that could hold data
    }
  };

  // Node: `node stream.js < link`. Reads at most MAX_INPUT * 4 bytes from stdin and prints the hint and a
  // line feed; an empty line means manual selection. The link is never taken from the command line.
  // Only the hint is printed: the file name digest is for the page and is never computed here.
  if (typeof require === "function" && typeof module === "object" && module && require.main === module) {
    (async () => {
      if (process.argv.length > 2) {
        process.stderr.write("usage: node stream.js < pasted-link   (never pass the link as an argument)\n");
        process.exitCode = 2;
        return;
      }
      const chunks = [];
      let size = 0;
      for await (const chunk of process.stdin) {
        chunks.push(chunk);
        size += chunk.length;
        if (size > MAX_INPUT * 4) break;
      }
      let text = "";
      if (size <= MAX_INPUT * 4) {
        try {
          text = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks));
        } catch {
          text = "";
        }
      }
      process.stdout.write((await globalThis.streamHint(text)) + "\n");
    })().catch(() => {
      process.stdout.write("\n");
      process.exitCode = 1;
    });
  }
})();
