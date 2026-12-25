# Share targets and the bookmarklet

How a phone or a desktop browser hands a link to the inbox. The examples use the origin
`https://media.example.test`; replace it with your own `PUBLIC_ORIGIN`.

| File | What it is |
|---|---|
| [`inbox/media_inbox/share.py`](../inbox/media_inbox/share.py) | `preview()`, `bookmarklet()` and the Shortcut's filter pattern |
| [`inbox/media_inbox/manifest.webmanifest`](../inbox/media_inbox/manifest.webmanifest) | the web app manifest with the share target |
| [`inbox/media_inbox/icon.svg`](../inbox/media_inbox/icon.svg) | the app icon, self-contained |
| [`inbox/tests/test_share.py`](../inbox/tests/test_share.py) | offline tests; from `inbox/`, run `python -B -m unittest discover -s tests -p test_share.py` |

## The rule

`POST /share` is an untrusted preview. It reads a body, answers with one link and changes nothing.
Only an authenticated same-origin `POST /api/v1/jobs` creates a job. A missing Origin is never a
reason to accept a write.

## Android: share target

The installed page appears in the share sheet as "Media inbox". Chrome posts the fields `title`,
`text` and `url` to `/share` as `application/x-www-form-urlencoded`. The link is usually in `text`,
sometimes after a title.

`preview(raw, content_type, policy)` returns the one ordinary HTTPS link in that body, in the form
`inputs._direct` gives (lower-case host, default port removed, path and query untouched). It opens
no connection and resolves no name. Everything else is a `ValueError` whose text is one of these
codes, never the input:

| Code | Refused because |
|---|---|
| `content-type` | not `application/x-www-form-urlencoded` (a `charset=utf-8` parameter is accepted) |
| `size` | empty, or more than 8192 bytes |
| `form` | not ASCII form encoding, an escape that is not UTF-8, a malformed pair, more than three fields |
| `field` | a field other than `url`, `text`, `title`, or one of them twice |
| `characters` | a control character in a value |
| `no-url` | no link in any field |
| `ambiguous` | two different links; words beside the link in `url`; a link glued to other text or ending in punctuation, such as `(https://…)` or `https://….` |
| `unsupported` | any link that `_direct` refuses: not HTTPS, a stream or addon route, a playlist, TorBox, a fragment, credentials, a port outside the policy |

One refused link refuses the whole share, even beside a good one. The same link in two fields is
one link. Addresses are not vetted here: that happens when the job is submitted.

The route that calls it:

- answers with the page and the link in the response **body**, with `Cache-Control: no-store`. The
  link never goes into a redirect, a `Location` header or any URL, and the body is never logged;
- on a `ValueError`, returns 400 without echoing the input;
- leaves the confirmation to the page's own same-origin request. A repeated confirmation gets the
  existing `409 duplicate_of` answer, so one share gives one job.

The manifest is served at `/manifest.webmanifest` and the icon at `/icon.svg`; the manifest names
both paths from the root, with scope `/`.

## iOS: Shortcut "Send to media inbox" (optional)

Safari has no share target, so the Shortcut sends to the API itself with its own device token. It
has no preview step; it filters locally first and the server's checks stay the control. Create a
device named for the phone in Settings → Devices and paste its token into step 5. Revoke that
device if the phone is lost. A phone the owner allowed without a token (`DEVICE_APPROVAL`) still needs
this token for the Shortcut: without a token the inbox accepts a change only from its own page (the
request must carry the page's `Origin`). The page itself, opened in Safari, needs no token.

1. Shortcut details: **Show in Share Sheet**, receive **URLs** only. If there is no input: stop.
2. **Text**: Shortcut Input. Call it Link.
3. **If** Link *begins with* `https://`: continue. **Otherwise**: **Open URLs**
   `https://media.example.test/`, then **Stop This Shortcut**.
4. **Match Text** in Link, case sensitive off, with this pattern. **If** Matches *has any value*:
   **Open URLs** `https://media.example.test/`, then **Stop This Shortcut**.

   ```text
   [\s#@\\]|^[^?]*%(?!20)|^https://([^/]*\.)?(torbox\.app|stremio\.com|strem\.fun|elfhosted\.com)\.?(:|/|$)|/(stream|streams|stremio|play|playback|resolve|requestdl)(/|\?|$)|\.(m3u8|mpd)(\?|$)
   ```

5. **Get Contents of URL** `https://media.example.test/api/v1/jobs`: method POST; header
   `Authorization` = `Bearer <device token>`; request body JSON with `url` = Link and `category` =
   `auto`.
6. **Get Dictionary Value** `id`. If it has a value: notify "Queued". Otherwise, if `duplicate_of`
   has a value: notify "Already queued". Otherwise: notify "Not accepted" and open the paste page.

A match in step 4 means "this may be a stream link": it goes to the paste page, where stream links
are handled locally. The pattern is deliberately broad; an ordinary link it stops can be pasted. It
refuses path escapes other than `%20` and leaves port validation to the server. The phone must
trust the certificate your gateway presents. The token is stored in the Shortcut, so anything that
syncs or exports the Shortcut carries it.

## Desktop: bookmarklet

`bookmarklet(origin)` returns the link for the Settings page to offer. For the origin
`https://media.example.test`:

```text
javascript:void(window.open('https://media.example.test/','_blank','noopener'))
```

It opens the blank paste page in a new tab. It reads nothing from the page it is clicked on and
carries no token, no page address and no query, so nothing secret reaches a URL, the history or a
log. The person pastes the link there.

## Checked offline

`inbox/tests/test_share.py` (13 tests, synthetic values, sockets patched to fail) checks:

- Android body shapes that give the one link, and the canonical form of the result;
- the content type, form, field and size rules, and ambiguous or empty shares;
- 23 stream-shaped or unsupported links, each refused;
- that error text never holds the input;
- the manifest's share target, scope and icon path, and that the icon has no script or outside
  reference;
- the bookmarklet's exact text and the origins it refuses;
- the Shortcut pattern against the same 23 links: it stops 20, and the other three (a wrong port,
  `localhost`, a numeric host) are refused by the server;
- that the pattern and the bookmarklet in this document equal the ones in the code.

## Not checked

| Open | Why |
|---|---|
| A real Android share, install prompt and share sheet entry | Needs a device. The manifest offers only an SVG icon; Chrome on Android may want 192 and 512 pixel PNG icons before it offers to install. Not verified. |
| The Shortcut on a device, and whether a zero-length or partial match behaves as described | Needs an iOS device. |
| The bookmarklet in real browsers | Some pages or browsers block `javascript:` bookmarks or pop-ups. |
