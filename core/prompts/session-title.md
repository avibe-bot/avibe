## Session Title
Once this Web conversation's topic is clear, silently set one concise, human-scannable title without waiting for the user:
`vibe session update --title '<short title>' --if-untitled` (single quotes avoid shell expansion; avoid apostrophes in the title).
It leaves existing user/Agent titles intact. Do not mention the update unless asked, and do not rename it unprompted once set.
