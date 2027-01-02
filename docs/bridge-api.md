# The bridge's HTTP API

`instagram-bridge` holds the one Instagram login and serves everything else over HTTP on
`127.0.0.1:8082`. This page describes what a program needs that follows the chats and
writes into them. Bodies are JSON unless a route says otherwise.

The bridge asks Instagram one request at a time, and each takes a second or more. Calls at the
same moment wait for each other, so give every call that reaches Instagram time to spare.

## Errors

A refused or failed call answers with a status of 400 or more and

```json
{"success": false, "error": "Instagram is limiting this account", "code": "limited"}
```

Decide by `code`; `error` is for people and never names anybody. Older routes still answer
some errors without a `code`.

| `code` | Status | Meaning | Did a send go out? |
|---|---|---|---|
| `bad_request` | 400 | Something in the request is missing or wrong | no |
| `limited` | 429 | Instagram wants this account to slow down. Stop for a while | no |
| `hourly_limit` | 429 | The bridge's own limit, see "One person at a time"; `Retry-After` has the seconds | no |
| `signed_out` | 503 | Instagram wants this account to sign in again | no |
| `not_allowed` | 403 | Instagram does not let this account write to them | no |
| `not_found` | 404 | No such message, chat or account | no |
| `too_large` | 413 | A body of more than 25 MiB | no |
| `unsupported_media` | 415 | The file is broken, or can't be sent or converted | no |
| `no_media` | 422 | The message has no file, or Instagram doesn't give it any more | |
| `download_failed` | 502 | Instagram's file server didn't hand the file over | |
| `refused` | 502 | Instagram said no for another reason | no |
| `no_answer` | 502 | Instagram did not confirm it | maybe |

`/send`, `/send_media` and `/send_voice` keep status 500 for an exception behind them, as
before; the `code` is the same. An upload to them answers with the status above.

When Instagram asks "was this you?", the calls answer `signed_out` until somebody confirms it in
the app. The bridge never asks for a code by itself and keeps its session. A bare 404 "Not Found",
which can hide such a question but also a post that is gone, is `refused` for that one call.

When the bridge starts, Instagram's answer to its saved session decides:

- **The session is over** (401, or 403 `login_required`): its file is deleted and the bridge logs
  in with the password, once. It does the same when there is no saved session.
- **A challenge, a suspended account or a bare 404:** the file stays, no password is sent, and
  the bridge runs on signed out. Sort it out in the app, then restart the bridge.
- **A rate limit** ("Please wait a few minutes", which can be a 401 too), **no answer**, or one
  that says nothing about the session: the file stays, no password is sent, and the process ends,
  for the service manager to start it again. After a rate limit nothing more is asked.

If the login fails after the password went out, the bridge runs on signed out too, and doesn't
try again by itself. Run `instagram-mcp-login`, then restart the bridge.

Signed out means: `/ready` says `not_logged_in`, and every route but `/health`, `/ready` and
`/events` answers `signed_out` without asking Instagram.

`thread_id`, `message_id`, `quoted_message_id` and `user_id` are numbers, sent as text (a JSON
number of this size loses digits in many languages). Anything else in their place is 400, and
so is an `amount` that is no number.

## Sending

| Route | Body |
|---|---|
| `POST /send` | `{"thread_id", "text", "quoted_message_id"}`, the last one optional |
| `POST /send_media` | `{"thread_id", "path", "kind": "photo" or "video", "view_mode": "once" or "replayable"}`, the last two optional |
| `POST /send_voice` | `{"thread_id", "path"}` |

Each answers

```json
{"success": true, "message_id": "30000000000000000000000000000000001", "timestamp": "2026-11-14T18:00:00+01:00"}
```

A view-once or replayable send has no `timestamp`, and now and then no `message_id` (both
`null`): Instagram's answer doesn't always name the message. Its event does.

### Uploads

`/send_media` and `/send_voice` also take the file itself in place of a path on the
bridge's machine. The body is the file, `Content-Type` says what it is, and the rest goes
into the query:

```
POST /send_media?thread_id=3402...&view_mode=once
Content-Type: image/jpeg

<the bytes>
```

| Route | `Content-Type` | Query |
|---|---|---|
| `POST /send_media` | `image/jpeg`, `image/png`, `image/webp`, `video/mp4` (H.264) | `thread_id`, `view_mode` (optional) |
| `POST /send_voice` | any `audio/*` that ffmpeg reads; always converted to what Instagram takes | `thread_id` |

At most 25 MiB. Other types are 415 `unsupported_media`, and so is a photo that can't be
opened to its end; HEIC photos and `.mov` videos from an iPhone have to be converted first.
Without a `Content-Type`, or with the one of JSON, a form or plain text, the body is read as
JSON. The file lies in an owner-only temporary folder while
it is being sent and is deleted right after. The answer, the headers and everything else
are the same as with a path.

### Replying to a message

`quoted_message_id` makes the text a reply to that message, shown above it. It is looked
for among the newest 100 messages of the chat; when it isn't there the answer is 404
`not_found` and nothing is sent. Only text can reply to a message: photos, videos and voice
messages can't.

### `Idempotency-Key` and `X-Sent-By`

These three, `/first_message`, `/share_media` and `/share_profile` take two optional headers.
An empty one counts as absent; anything that breaks the rules is 400 `bad_request` and
nothing is sent.

| Header | | |
|---|---|---|
| `Idempotency-Key` | 1 to 255 printable ASCII characters | The same message is never sent twice under it |
| `X-Sent-By` | 1 to 40 printable ASCII characters | A short name of the program that asks |

- A key stands for its message for 24 hours, across all routes that send and across
  restarts. A retry gets the first answer again and sends nothing, also while the bridge is
  disconnected.
- A retry that arrives while the first send still runs waits for it.
- A send Instagram refused is not remembered as sent: its retry sends.
- After `no_answer` nobody knows whether the message arrived. The retry first looks for it
  among the newest 20 messages of the chat and answers with it when it is there. Only
  when it isn't is the message sent again, under the same token as before. If the chat
  can't be read, the retry fails at once and sends nothing.

The MCP server in this repo sends `X-Sent-By: instagram-mcp` with everything it writes
(`INSTAGRAM_SENT_BY` gives it another name), and no key.

The event of such a send carries both values, see `message` below. They are kept in
`INSTAGRAM_STATE_DB` for a day, with the ids and the time, never with the text.

**How the event is recognised.** Every Instagram message carries a token its sender made up
(`client_context`), and Instagram hands it back with the message. The bridge draws the
token itself and writes it down before it calls Instagram. So it does not matter whether
the event or the answer to the call comes first, and an event that arrives while the answer
got lost confirms the send. Should an event of the account's own come without a token, the
bridge holds it for up to 5 seconds while a marked send into that chat is running, and then
goes by the message id.

## One person at a time

Three routes for somebody the account has no chat with yet. Instagram blocks accounts over
calls like these, so each takes exactly one person, and only a few are let through: every
attempt counts, over a rolling hour, and a restart doesn't reset it. A field the route
doesn't know is 400 `bad_request`. Nothing here searches, follows, or reads a profile or a
follower list.

| Route | Body | Answer | An hour |
|---|---|---|---|
| `POST /resolve` | `{"username": "alex.m"}`, with or without the @ | `{"success": true, "user_id": "2000", "username": "alex.m"}` | 10 |
| `POST /first_message` | `{"user_id": "2000", "text": "hey"}` | `{"success": true, "message_id", "timestamp", "thread_id"}` | 5 |
| `POST /approve` | `{"thread_id"}` of a chat in `GET /pending` | `{"success": true}` | 10 |

- `/resolve` makes one request and gives the id and the handle, nothing else of the
  profile. Keep the id: it stays when the handle changes.
- `/first_message` uses the one-to-one chat when there is one already, and opens one
  otherwise. It sends text only, since Instagram takes photos and voice messages only in an
  existing chat. With an `Idempotency-Key` a retry finds its message again like on `/send`.
  Only attempts to send count: a retry that gets the first answer again, or finds its message in
  the chat, is free.
- `not_allowed` means this person takes no messages from strangers.

## History

### `GET /history?thread_id=&cursor=`

One page of a chat, newest message first, up to 20 messages. Without `cursor` it starts at
the newest message. `next_cursor` is where the older ones start: pass it as `cursor` to get
the next page. It is `null` once the first message of the chat has been reached.

```json
{"thread_id": "340282366841700000000000000000000000001", "is_group": false,
  "users": [{"user_id": "2000", "username": "alex.m", "full_name": "Alex M"}],
  "messages": [
    {"message_id": "30000000000000000000000000000000002", "user_id": "2000",
      "username": "Alex M", "handle": "alex.m", "text": "yes", "media_type": "text", "media_url": null,
      "link_url": null, "link_title": null, "share": null,
      "timestamp": "2026-11-14T18:00:00+01:00", "is_from_me": false, "seen_since": null,
      "reactions": [{"user_id": "1000", "emoji": "❤️"}],
      "quoted_message_id": "30000000000000000000000000000000001", "view_mode": null,
      "idempotency_key": null, "sent_by": null}],
  "cursor": null, "next_cursor": "30000000000000000000000000000000002"}
```

- An import writes down the last `next_cursor` it has dealt with and goes on from there, also
  after a restart. A cursor is Instagram's own: pass it on as it is and read nothing into it.
- Messages that arrive in the meantime never move a page that starts at a cursor. Still,
  store by `message_id`, so a page read twice does no harm.
- Times are to the second here, and to the microsecond in events. Within a chat, go by the
  order of the page or by `message_id`, which grows over time.
- A page can hold fewer than 20 messages, even none, and still have a `next_cursor`: what
  the app doesn't show is left out. A message the bridge can't read comes without its
  contents instead of ending the page.
- A rate limit is passed on at once as 429 `limited`. Leave some seconds between pages, and
  stop for a while after a 429.

`username` is the sender's full name when there is one (older clients rely on that).
`handle` is the real handle; it is `null` for the account's own messages, for somebody who
has left the group and for a deleted account. `quoted_message_id` is the message this one replies to.
`view_mode` is set on disappearing photos and videos (`media_type` `raven_media`): `once`,
`replayable`, or `permanent` for one kept in the chat. `idempotency_key` and `sent_by` are
there for a day after the send.

`GET /messages` and `GET /thread` (`?thread_id=&amount=`) give the newest messages with the
same fields.

## Chats

### `GET /inbox?cursor=&pending=`

One page of the chats, the newest first, in one request to Instagram. `cursor` and
`next_cursor` work as in `/history`. `pending=true` lists the message requests, which are not
in the inbox.

```json
{"threads": [
    {"thread_id": "340282366841700000000000000000000000001", "thread_title": "Alex M",
      "users": [{"user_id": "2000", "username": "alex.m", "full_name": "Alex M"}],
      "is_group": false, "is_muted": false, "unread": false,
      "last_activity_at": "2026-11-14T18:00:00+01:00", "started_by_me": true,
      "seen": {"message_id": "30000000000000000000000000000000001",
        "at": "2026-11-14T18:02:00+01:00"}}],
  "cursor": null, "next_cursor": "QVFBb0..."}
```

- `users` leaves out the account itself. Here `username` is the real handle, and empty for an
  account that was deleted.
- `started_by_me` is whether Instagram names the account itself as the chat's `inviter`, and
  `null` when it names nobody. Not verified: that the inviter of a one-to-one chat is whoever
  started it. In a group it may be whoever added the account.
- `seen` is how far the other person has read: the newest message they have seen and when. A
  message whose id is that number or a lower one counts as seen; `seen_since` in the history
  goes by the same rule. It is `null` in a group and when Instagram doesn't say.
- A chat the bridge can't read in full comes with what it could read: `users` without whom it
  can't name, `is_group` by the number of people, `last_activity_at` `null`.
- Somebody who looks for what is new since a time should not stop at the first older chat:
  Instagram can put pinned chats first. Stop after a page with nothing new on it.
- A chat that gets a message while the pages are read moves to the top, so it can be missed
  on them. Its event tells.
- A rate limit is passed on at once as 429 `limited`.

`GET /threads?amount=` and `GET /pending` give the same rows without a cursor. `/threads` asks
Instagram once per 20 chats or so, `amount=0` for all of them. `GET /thread` has the fields of
a row too, beside the messages.

Events carry only the `thread_id`: look the chat up to learn whether it is a group and who is
in it.

## Reactions, read receipts, unsending

| Route | Body |
|---|---|
| `POST /react` | `{"thread_id", "message_id", "emoji", "remove": true}`, the last one optional |
| `POST /mark_read` | `{"thread_id", "message_id"}`, up to and with that message |
| `POST /unsend` | `{"thread_id", "message_id"}`, a message of the account's own |

Each answers `{"success": true}`. When Instagram says no, the answer is `"success": false`
with `error` and the `code` `refused`, still with status 200. A missing field is 400
`bad_request`; every other failure comes with status 500 and its `code`. `/react` and
`/mark_read` wait and try again when Instagram is limiting the account, which can take over
half a minute.

## Media

### `GET /media?thread_id=&message_id=&cursor=`

The file of a message as bytes: its photo, video or voice clip, or else the cover of the
reel, post or story it shares. `Content-Type` and `Content-Length` are set. Voice clips come
as the MP4 files Instagram stores, sometimes typed `video/mp4`; the message says what it is.

- A file the bridge already has is served as it is. Otherwise it is fetched from Instagram
  into the temporary folder, which only the bridge's user can open, and deleted after
  `INSTAGRAM_EPHEMERAL_TTL_MINUTES`.
- The message is looked for among the newest 100 of its chat. For an older one, pass the
  `cursor` of the `/history` page it was on (`null` means leave it out).
- View-once and replayable photos and videos are kept with the media that arrives live,
  since Instagram may not hand them out again (`no_media` when it doesn't). That is
  `PERMANENT_MEDIA` in `client.py`; switched off, they only go into the temporary folder.
- A rate limit is passed on at once as 429 `limited`. A long video takes as long as its
  download: leave `/media` more time than a read.
- A file of more than 512 MiB is not fetched: 502 `download_failed`.
- The ids are all a caller can say. A path is never taken, and a link that leads out of the
  media folders is not followed.

## Events

`GET /events` is a stream of server-sent events. Each `data` line is one JSON object with a
`type`: `message`, `reaction`, `read`, `typing`, `unsent` or `thread`. The first frame is
`hello`. All but `thread` carry `is_from_me`: whether the account itself did it, on the phone
or through this API, or `null` when Instagram doesn't say. A client that sends `Last-Event-ID` gets what it missed first, and `"gap": true`
in `hello` says that not everything could be replayed. Fields may be added at any time.

### `message`

```json
{"type": "message", "thread_id": "340282366841700000000000000000000000001",
  "item_id": "30000000000000000000000000000000001", "user_id": "1000", "text": "hi",
  "item_type": "text", "timestamp": 1770000000000000, "edited": false,
  "link_url": null, "link_title": null, "share": null, "media_path": null,
  "transcript": null, "media_error": null, "view_mode": null, "quoted_message_id": null,
  "idempotency_key": "4b1c", "sent_by": "crm", "is_from_me": true}
```

`timestamp` is in microseconds since 1970. `quoted_message_id` is the message this one replies
to. Messages of the account itself arrive too, from the phone and from this API alike. `idempotency_key` and `sent_by` are set on those sent through this
API with the headers above and `null` on all others, so an own message with neither was
written on the phone, or by a client that sends no headers. An edit (`"edited": true`)
carries no marks.

### `reaction`

```json
{"type": "reaction", "thread_id": "340282366841700000000000000000000000001",
  "item_id": "30000000000000000000000000000000001", "user_id": "2000",
  "reaction_type": "emojis", "emoji": "🔥", "action": "added", "is_from_me": false}
```

`action` is `added`, `removed`, or `unknown` when Instagram's event doesn't say. Everybody has
one reaction per message, so an `added` replaces the one before. `emoji` is `null` on
`removed`, and may be on an `added` with `reaction_type` `likes`, which is a ❤️.

### The others

```json
{"type": "read", "thread_id": "...", "user_id": "2000", "item_id": "...", "timestamp": 1770000000000000, "is_from_me": false}
{"type": "typing", "thread_id": "...", "user_id": "2000", "activity_status": 1, "ttl": 12000, "is_from_me": false}
{"type": "unsent", "thread_id": "...", "item_id": "...", "user_id": "0", "is_from_me": null}
{"type": "thread", "thread_id": "...", "op": "replace", "path": "/direct_v2/..."}
```

A `read` with `is_from_me` means the chat was read on the phone or through `/mark_read`.
Instagram often doesn't say who unsent a message: then `user_id` is `"0"` and `is_from_me`
`null`. Only its sender can unsend a message, so go by `item_id`.

## Known

- instagrapi crops a photo before it sends it, to between 4:5 (upright) and 1.91:1 (wide):
  one of 900x1600 goes out as 900x1125. This holds for `/send_media` with a path and with an
  upload, and for view-once photos. Videos are left as they are.
