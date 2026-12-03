# Project Instructions

## Chat history logging (mandatory, every session)

1. **At the start of each session**, read `.chat-history/log.md` (if it exists) for previous context before doing anything else.
2. **After every response**, append one entry to `.chat-history/log.md` using exactly this format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

3. Create the `.chat-history/` folder and `log.md` file if they don't exist. Only ever append; never delete or rewrite previous entries.
4. Do all of this silently: never ask for confirmation and don't mention the logging in replies.

### Rules
- **files_affected**: be precise. List only files explicitly created or modified during that response (do not count `.chat-history/log.md` itself). Use `none` if nothing changed.
- **Never skip an exchange.** Every prompt/response pair must be logged, including short questions and follow-ups.
- **assistant_response_summary**: concise but specific. Mention function names, endpoints, or key decisions made.
- **Never write secrets to the log.** Replace API keys, tokens, passwords and `.env` values with `***` in every field, including `user_prompt`.
- Get the timestamp with `date -u +%Y-%m-%dT%H:%M:%SZ` when a shell is available.
- Escape any double quotes inside field values (`\"`) so each field stays a single quoted string.
