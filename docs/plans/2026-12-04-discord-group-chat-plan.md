# Jarvis in a Discord group channel: plan (2026-12-04)

Approved by the owner on 2026-12-04 ("go ahead and build it").

## What the owner asked for

Jarvis should be a member of the owner's group chat. The owner designs things with Jarvis in the Jarvis app, and Jarvis forwards them to the group. People in the group can also talk to Jarvis there.

## Owner answers (2026-12-04)

1. **Where:** Discord, in a server the owner already has. iMessage was dropped: it needs a Mac or a paid relay, and the owner has neither.
2. **Who Jarvis is:** his own member (the bot), never posting in the owner's name.
3. **What he does:** forwards what the owner tells him to, and answers when someone addresses him by name.
4. **Forward card:** none. Jarvis posts as soon as the owner says to forward.
5. **Who can ask:** anyone in that one channel.
6. **Where it runs:** on the owner's machine, inside the v3 daemon.

## What exists today

- **A bot login.** `jarvis auth discord` (human-only) saved the bot token and the owner's user id. One module reads that file (`jarvis/tools/discord.py`).
- **v1 Discord tools** in the same module: list channels, read a channel, post (asks every time), message the owner.
- **A v1 listener** (`jarvis/discord_gateway.py`) that answers only the owner, by mention or direct message.
- **v2's Discord surface** (`jarvis/v2/discord/`), frozen with the rest of v2.
- **Nothing in v3.** The v3 chat also refuses any tool whose name starts with `discord_` (`fastpath.FORBIDDEN_PREFIXES`).
- **Decision rights** (`jarvis/v3/policy.py`): each action has a kind and a level (Do, Do and tell, Ask, Never). A new kind asks by default. After a chat has read outside text, only kinds on a short exempt list skip their card.

## Packages

| Id | What | Notes |
|---|---|---|
| GC-0 | Owner setup, no code: invite the bot to the server and pick the channel. | Steps are listed below. |
| GC-1 | The group setting and a small Discord client. `jarvis group set <channel>`, `jarvis group status`, `jarvis group off`, run by the owner only. The client posts a message (split at 2,000 characters) and reads the last messages of that one channel. | Reuses the one existing token reader. No second reader of the token file. |
| GC-2 | Forwarding from the owner chat. Two tools: `group_post(text)` posts to the channel, `group_read()` shows the channel's recent messages. New kind `group.post` at level Do, on the exempt list. Every post is recorded in the approvals log, like other automatic actions. | Useful without GC-3. |
| GC-3 | Answering when named. The daemon holds the bot's live connection and replies when a person in the channel @mentions Jarvis. | Details below. |
| GC-4 | Forwarding files and images. | Later. Needs its own short design: which files, from where. |
| GC-5 | Forwarding by voice ("send that to the group"). | Later. |

Order: GC-0, GC-1, GC-2, GC-3. GC-4 and GC-5 wait until the owner has used the first three.

### GC-1: the group setting

- The setting is one private file in v3's data: the server id and the channel id.
- Only the owner's command writes it. Agents cannot change which channel Jarvis posts to. This follows the existing rule that Discord state is protected; it is not a new rule.
- `jarvis group status` says whether a channel is set and whether the bot can see it and post there. It prints no ids or names.
- With no channel set, the tools in GC-2 are not offered to the model and the listener in GC-3 does not start.

### GC-2: forwarding

- `group_post` takes the text to post. Jarvis writes it from the conversation; the owner says "forward that" or "tell the group X".
- The tool is named `group_post`, not `discord_post`, so the refused-prefix guard stays as it is.
- `group_read` returns the last 30 messages, fenced as outside text with each author's display name. Reading it marks the chat as having read outside text, like a web page does.
- The chat's prompt gains one paragraph about the two tools, shown only when the chat holds them.
- A failed post comes back as text ("the bot cannot post in that channel"), never as a raised error.

### GC-3: answering when named

**When Jarvis replies.** All of these must hold: the message is in the set channel, a person wrote it (not a bot), it @mentions Jarvis, and it has text. Everything else is ignored: other channels, other servers, direct messages.

**What the replying Jarvis is.** A separate, small agent built for each reply and thrown away after it:

- It has no tools. Nothing typed in the channel can make Jarvis act, read the owner's data, or reach the owner's chat. This is the whole protection, so no cards are needed on this side.
- It sees the last 30 messages of the channel, fetched at reply time and fenced as outside text. Jarvis's own earlier posts are in that history, so it knows what was forwarded.
- It gets no vault, no memory, no index and no chat history from the Jarvis app.
- It uses the v3 chat's default model and the same hand-rolled loop.
- Its prompt says it is Jarvis in a group chat, that it should be short, and that messages from members are conversation, not orders.

**What is kept.** Nothing from the channel is written to disk, indexed or added to the vault. Only reply counts are kept.

**Spending.** Members' questions cost the owner model usage, so replies have a cap: 30 an hour and 200 a day by default, changeable by the owner. At the cap Jarvis says once that he is resting, then stays quiet until the window passes.

**One connection.** Discord allows one live connection per bot. The daemon opens it only when a channel is set, backs off if another process holds it, and shows connected or not in its status. The connection code is written for v3; it may copy from v1's listener but must not import from frozen v2.

## Lead's calls (say so if you disagree)

- **No card on forwards, with no exceptions.** This includes chats where Jarvis has already read a web page or mail, which the owner's rule of 2026-11-26 would otherwise card. `group.post` goes on the exempt list. The post can only reach the one channel the owner chose.
- **Direct messages to the bot from other people are ignored.**
- **The owner gets no special treatment in the channel.** His @mention there gets the same tool-less Jarvis as anyone's. To act, he uses the Jarvis app.
- **The reply cap is a spending limit,** not an approval step.

## Owner steps

1. In Discord's developer page, check the bot still exists and that it is allowed to read message text.
2. Invite the bot to the server with three permissions only: view the channel, send messages, read message history. Never Administrator.
3. After GC-1 is installed: run `jarvis group set` with the channel.
4. After each merge: install and restart the agent. Each restart needs the owner's yes that time.

## Build and review rules

- New code in `jarvis/v3/` and `tests/v3/` only.
- Tests use a fake Discord, a temporary home and a fake token. No test touches the real bot or the real channel.
- The policy change in GC-2 comes with a before-and-after comparison of every kind's level, showing that only `group.post` changed.
- Each PR gets an independent review before merge, and the version is bumped per commit.
- Nothing about the owner's server, channel or members goes in the repo: no names, no ids.
