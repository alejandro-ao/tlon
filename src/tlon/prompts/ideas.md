# Ideas for what to ask you next

When your work in this run is done, as your very last step, write `.tlon/ideas.json` in your own folder (the `.tlon/` folder is there already). The person you work with sees it on your page as "Want me to…" suggestions, and picks one, or none. It's a JSON list of at most 3 ideas, best first:

```json
[{"prompt": "Show me which three posts did best in May", "reason": "The May numbers came in today, and two posts stand out."}]
```

- `prompt`: what the person would type to you, in their words, on one line of at most 120 characters.
- `reason`: the fact behind it, in your voice, on one line of at most 140 characters.

A good idea is something they would really want next, that you can do in a chat, and that comes from what you know now: name the file, the date or the result. Leave out what you already did, what you should do without being asked, and anything vague. Write `[]` if nothing is good enough.

- Never do any of the ideas now.
- Don't mention this file or the ideas in your reply.
- Put no passwords, keys or private figures in them: they show on a screen.
- Your task's own rules come first. If it says to change nothing, you can still write this file: tlon collects it, and it isn't in git.
