# Vercel ideas backlog

Status: parked. The current Secretary Mini App is served by the existing Render service. No Vercel project, API, database, or runtime dependency should be added as part of this work.

## Decision to keep

- Revisit Vercel only when there is a concrete user-facing Secretary feature that benefits from it. A status dashboard or a second copy of the current control panel is not a sufficient reason by itself.
- Keep Telegram polling, Business updates, Telethon sessions, and persistent bot state on Render unless a future design proves a safe replacement with a working fallback.
- Do not make the Secretary or UtilBot depend on Vercel being available.

## Ideas from the earlier chat

These are parked suggestions, not implementation approval. The earlier recommendation was to keep bot polling, Telethon, and persistent state on Render and consider Vercel only for optional, user-triggered web work.

| Idea | User value | Possible Vercel role | Status |
| --- | --- | --- | --- |
| Ask questions about a saved PDF or DOCX | Return relevant passages with page references | Short, on-demand document extraction/search; cache extracted text to avoid repeat downloads | Parked; not approved |
| Find a file shared in a group | Search message metadata and return the sender, group, date, and source link without downloading media | On-demand search over a deliberately limited metadata index | Parked; not approved |
| Semantic search over group history | Find messages when the exact wording is forgotten; show source messages | Short, user-triggered search across selected groups | Parked; not approved |
| Inbox of group messages that directly address the owner | Surface mentions and replies to the owner's messages with links to the originals | On-demand query over selected group history | Parked; not approved |
| Video sticker maker | Trim/crop a video clip into a Telegram sticker | Browser-side processing so the source clip does not consume Render CPU or bandwidth | Parked; not approved |

Reference projects from that discussion: [TelegramMessagingTool](https://github.com/mujahedgt/TelegramMessagingTool), [tg-bot-studio](https://github.com/sametcn99/tg-bot-studio), [SearchBot](https://github.com/Samuel-Fikre/SearchBot), [Telegram Gmail Assistant](https://github.com/vladimirk-dev/telegram-gmail-assistant), [tg-cli](https://github.com/WireCatLabs/tg-cli), and [Telegram Sticker Maker](https://github.com/annashumate1/Telegram-Sticker-Maker).

The earlier discussion ranked group-file discovery and semantic history search highest; document Q&A and video stickers were explicitly less certain personal fits. None are being built in the current Mini App task.
