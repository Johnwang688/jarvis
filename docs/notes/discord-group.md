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

## Tests

`tests/v3/group_chat_check.py` (acceptance), `tests/v3/group_chat_build_check.py`,
`tests/v3/group_review_setting_delivery_check.py` (review) and
`hud3/tests/group_post_card.test.tsx`. They use a fake Discord and a temporary home.
The policy check compares every other kind's verdict with `origin/main`
(`P1_MAIN_FILES`).
