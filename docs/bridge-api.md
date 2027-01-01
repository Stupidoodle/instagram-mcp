# The bridge's HTTP API

`instagram-bridge` holds the one Instagram login and serves everything else over HTTP on
`127.0.0.1:8082`. This page describes what a program needs that follows the chats and
writes into them. Bodies are JSON unless a route says otherwise.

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
| `signed_out` | 503 | Instagram wants this account to sign in again | no |
| `not_allowed` | 403 | Instagram does not let this account write to them | no |
| `not_found` | 404 | No such message, chat or account | no |
| `unsupported_media` | 415 | The file can't be sent or converted | no |
| `refused` | 502 | Instagram said no for another reason | no |
| `no_answer` | 502 | Instagram did not confirm it | maybe |

`/send`, `/send_media` and `/send_voice` keep status 500 for an exception behind them, as
before; the `code` is the same.

## Sending

| Route | Body |
|---|---|
| `POST /send` | `{"thread_id", "text"}` |
| `POST /send_media` | `{"thread_id", "path", "kind": "photo" or "video", "view_mode": "once" or "replayable"}`, the last two optional |
| `POST /send_voice` | `{"thread_id", "path"}` |

Each answers

```json
{"success": true, "message_id": "30000000000000000000000000000000001", "timestamp": "2026-11-14T18:00:00+01:00"}
```

A view-once or replayable send has no `timestamp`, and now and then no `message_id` (both
`null`): Instagram's answer doesn't always name the message. Its event does.

### `Idempotency-Key` and `X-Sent-By`

All three take two optional headers. An empty one counts as absent; anything that breaks
the rules is 400 `bad_request` and nothing is sent.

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
  can't be read, the retry fails and sends nothing.

The event of such a send carries both values, see `message` below. They are kept in
`INSTAGRAM_STATE_DB` for a day, with the ids and the time, never with the text.

**How the event is recognised.** Every Instagram message carries a token its sender made up
(`client_context`), and Instagram hands it back with the message. The bridge draws the
token itself and writes it down before it calls Instagram. So it does not matter whether
the event or the answer to the call comes first, and an event that arrives while the answer
got lost confirms the send. Should an event of the account's own come without a token, the
bridge holds it for up to 5 seconds while a marked send into that chat is running, and then
goes by the message id.

## Events

`GET /events` is a stream of server-sent events. Each `data` line is one JSON object with a
`type`: `message`, `reaction`, `read`, `typing`, `unsent` or `thread`. The first frame is
`hello`. A client that sends `Last-Event-ID` gets what it missed first, and `"gap": true`
in `hello` says that not everything could be replayed. Fields may be added at any time.

### `message`

```json
{"type": "message", "thread_id": "340282366841700000000000000000000000001",
  "item_id": "30000000000000000000000000000000001", "user_id": "1000", "text": "hi",
  "item_type": "text", "timestamp": 1770000000000000, "edited": false,
  "link_url": null, "link_title": null, "share": null, "media_path": null,
  "transcript": null, "media_error": null, "view_mode": null,
  "idempotency_key": "4b1c", "sent_by": "crm"}
```

`timestamp` is in microseconds. Messages of the account itself arrive too, from the phone
and from this API alike. `idempotency_key` and `sent_by` are set on those sent through this
API with the headers above and `null` on all others, so an own message with neither was
written on the phone, or by a client that sends no headers. An edit (`"edited": true`)
carries no marks.
