# Discord group channel (v3)

Current rules for Jarvis in the owner's Discord group channel. Owner decisions of
2026-12-04; the plan is [here](../plans/2026-12-04-discord-group-chat-plan.md).

## Forwarding from the owner chat

- The owner picks one channel with `jarvis group set <channel link>`. `jarvis group status`
  and `jarvis group off` show and clear it. No command prints an id or a name.
- The setting is one private file in Jarvis's credential folder
  (`config.DISCORD_GROUP_PATH`). Existing credential-folder rules keep agents from
  writing it. Agents never change which channel Jarvis posts to.
- `group_post` posts text to that channel as the Jarvis bot. Its kind is `group.post`,
  level Do, and it is exempt from the card that follows outside text: the owner chose
  no card for forwards. Phone turns, a switched-off automatic mode and the per-turn cap
  still show a card, as for every automatic action.
- A post pings nobody (`allowed_mentions` is empty), is split at Discord's 2,000
  characters, carries at most 6,000 characters and is redacted like feed text before
  it is shown or sent.
- When a later part of a long post fails, the error says how many parts were already
  posted. A setting file that is a link is refused.
- `group_read` returns the channel's last 30 messages as fenced outside text. Reading
  it marks the chat as having read outside text.
- Both tools are offered only while a channel is set. The tool is not named
  `discord_*`: that prefix stays refused in the v3 chat.
- One module reads the bot token (`jarvis/tools/discord.py`). `jarvis/v3/group.py`
  calls through it and holds no token.

## Answering when named

- Jarvis replies to a person who directly @mentions the bot in a normal message
  or reply in the configured server and channel. There must be text left after
  removing the mention. Bots, webhooks, direct messages, role mentions and
  @everyone alone do not trigger replies.
- The responder has no tools. It sees the question and up to the channel's last
  30 messages, with no access to the owner's data. Jarvis stores no channel
  messages on disk.
- Replies are capped at 30 per sliding hour and 200 per sliding day by default.
  Set `JARVIS_GROUP_REPLIES_PER_HOUR` and `JARVIS_GROUP_REPLIES_PER_DAY` to adjust
  those limits. At the cap Jarvis gives one notice and then stays quiet until
  it can answer again.
- The daemon keeps one gateway connection while a channel is set. The
  `group` field in daemon status shows whether a channel is set, whether the
  bot is connected and any problem that stopped the listener.
- A connection whose heartbeats go unanswered is dropped and reconnected. A reply
  is not posted when the channel was turned off or changed while the model answered.
- The reply cap counts answers. The model client may retry a failed request, so one
  answer can make up to three requests.
- If Discord refuses the login, the listener stops and reports “Discord refused
  the bot login. Run jarvis auth discord again.” If Discord refuses the intents,
  it reports “Discord does not let the bot read message text. Turn on Message
  Content Intent for the bot, then restart Jarvis.”

## Tests

`tests/v3/group_chat_check.py`, `tests/v3/group_listener_check.py` (acceptance),
`tests/v3/group_chat_build_check.py`, `tests/v3/group_listener_build_check.py`,
`tests/v3/group_review_setting_delivery_check.py`,
`tests/v3/group_review_lifecycle_check.py` (review) and
`hud3/tests/group_post_card.test.tsx`. They use a fake Discord and a temporary home.
The policy check compares every other kind's verdict with `origin/main`
(`P1_MAIN_FILES`).
