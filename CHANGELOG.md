# Changelog

## 0.2.88

- New tools `pronunciations.list` and `pronunciations.update`: a saved list of words and how to say them, shared by the workspace. An update sends only the words to add, change or remove. `audio.synthesize` uses the saved list in OAuth sessions, and says so when it changed the text; `useSavedPronunciations: false` leaves it out. In an API-key session send `useSavedPronunciations: true`. A word in `pronunciations` wins over the saved one.
- `docs.get("changelog")` reads the public changelog, newest entries first. `docs.search` finds it for "what is new".
- `sessions.phone.create` and the server instructions say to ask for the handoff number at most once per task, and not to ask or offer again after the user says no.
- `audio.synthesize` voices a script that no allowed model takes in one request. It first sends the full text as before. Only after a `TEXT_TOO_LONG` refusal does it split the text at sentence ends, voice the parts with the provider, model and sample rate of the first part, and return one joined WAV with one cost. `parts` gives the place of each part in the text and in the audio. A joined file holds at most 69 minutes at 16 kHz, 46 at 24 kHz, 25 at 44.1 kHz or 23 at 48 kHz.
- When a part fails, or time or credit runs out, `audio.synthesize` returns the finished parts and lists the missing text in `missing_parts`, with `may_be_billed` for each. It sends a part again only when the first try was certainly not billed.
- `audio.synthesize` takes `timestamps`: start and end times for each sentence and word. The text of the result has them too, for apps that show the model only text: all sentences, and words up to 40,000 characters. They come from a transcription of the finished audio, which is billed. If it fails, the audio is still returned.
- `audio.synthesize` takes `preview_voices`: up to 4 voice ids that speak the first sentence of the text. Each sample is billed.

## 0.2.87

- `voices.search` says how to read `notice` and how to page the Voice Library with `library.next_cursor`. `accent` also takes a country.
- `agents.update` says that an agent can transfer a call only with a `transfer_call` tool.
- `audio.synthesize` documents `pronunciations`: `[{word, sayAs}]`, for a word the voice says wrong or an acronym it spells out. The list goes with one request. When the server does not confirm that it used the list, the result says so.
- `audio.synthesize` documents `speakBracketedText`. Text in square brackets is still not spoken by default. The result now names the text that was left out.
- The `sampleRate` text of `audio.synthesize` no longer says that 16000, 44100 and 48000 usually fail: it depends on the provider and model. The tool description says that OAuth sessions always use the Platform endpoint, never the Router.
- A provider key error blames your own key only when the server says that your key was refused.

## 0.2.86

- In Claude Code and Cowork, a synthesized WAV over 8 MB is attached as an MP3 copy (64 kbps), up to about 17 minutes of speech. Before, a clip longer than about 2.5 minutes came only as a download link, which some sandboxes cannot open. The link still gives the full WAV. `audio.synthesis.get` does the same for a stored clip.

## 0.2.85

- `sessions.phone.create` no longer calls the workspace's one short call abroad free: the note says it is paid from the workspace's credit.
- `audio.synthesize` and the expired-link message say a download link lasts up to 12 hours, not 15 minutes.

## 0.2.84

- In Claude Code, the server instructions say when the Speko team has replied to a support ticket the user has not read, so the user hears about it at the start of a session, before any Speko tool runs. Other clients get the same instructions as before. The check takes at most 1.5 seconds and a failure only drops the notice.
- New `ticket` prompt (`/mcp__speko__ticket` in Claude Code): shows the team's latest reply and sends an answer after the user confirms it.

## 0.2.83

- `audio.synthesize` takes an optional `search_ref`, where the server also serves `voices.search`: the `search_ref` of the row the voice came from. It goes to the platform as `searchRef` and links the search to the voice used. It does not change the audio, the route or the cost, and a synthesis that the Router serves drops it.
- `voices.search` describes one price per voice: what the workspace pays (`price.billed_per_1k_units_usd`), and the same rate per minute of speech (`price.estimated_per_min_usd`). It no longer names the markup or the list price.
- Tool descriptions no longer give Speko prices, plan contents or the markup (`sessions.phone.create`, `phone_numbers.available.search`, `phone_numbers.create`, `billing.top_up_link.create`, `voice_clones.create`, `support.ticket.create`, Studio). Each points to the result that has the current price for the workspace. `receptionist.go_live` keeps its prices, because it buys a number and returns no price first.
- The cost note on `audio.synthesize` and `audio.transcribe` says that `cost_usd` is what Speko charged and replaces an earlier estimate.

## 0.2.82

- The speech player plays in ChatGPT. ChatGPT's policy (`media-src 'self'`) refuses the `data:` and `blob:` audio the player used, so it now falls back to Web Audio with its own Play button and seek bar.
- The speech player's Download button works in hosts that block downloads from the frame: it asks the host to save the file (`ui/download-file`) or, where the host does not support that, opens the signed link. The player's URI is now `ui://speko/audio-player-v2.html`, because ChatGPT caches a view by URI; the old URI serves the same player.

## 0.2.81

- `audio.synthesize` and `audio.synthesis.get` accept the short audio links the platform now returns, and read the clip through them for the inline player.
- The speech player shows an Open audio link on every clip that has one, and says so when the host app cannot play the audio. Before, such a host left a silent 0:00 player.

## 0.2.80

- `audio.synthesize` does not send a request that the same refusal covers within 90 seconds: after `PROVIDER_REQUIRES_TOP_UP`, a request whose pins all belong to the refused provider (its allowlist, a `provider:model` or bare `eleven_*` model, or the voice id the refused request used); after `INSUFFICIENT_CREDITS`, any synthesis. The tool returns the first refusal again with one sentence that says it was not sent. Agents had sent every part of a long script after the first refusal.
- An out-of-credit refusal says that every request that needs credit, including the remaining parts of a longer job, gets the same refusal until credit is added (ChatGPT: until the balance changes).
- `OUTBOUND_RATE_LIMITED` gets its own next step: no call was placed, a new call fails the same way until a call in progress ends or `retryAfterSeconds` passes, and `sessions.list` shows the calls in progress. It replaces "Retry the Speko MCP request".
- `voices.search` says that a row with `available_after_first_top_up: true` runs on Speko's keys only after the workspace's first top-up (not on ChatGPT).
- Payment refusals no longer split workspaces between an "Add credit button" sentence and plain text: every workspace gets the top-up link as text. The button experiment ended with no lift.

## 0.2.79

- `audio.synthesize` and `audio.transcribe` results give what the request cost when the platform reports it: `cost_usd`, `billed_quantity`, `billed_unit`, `rate` and `balance_after_usd`. A linked synthesis also says it in its text. A Router synthesis gives `billed_quantity` in characters and no cost. ChatGPT, which names no prices, gets none of these fields. Results from a platform that sends no usage are unchanged.
- `sessions.phone.create` and `phone_numbers.create` name the $0.09 per minute price as the phone call price, and `voices.search` tells the model to estimate a job from the voice's `price.billed_per_1k_units_usd` (the workspace's rate after its plan markup), with the list price as the fallback. A model had priced a 17.5-minute narration at the call rate.
- `voices.search` says a machine judge checked some English `styles` tags and no person has checked them, and that a voice's `price` is for `price.language`.
- `voices.search` reads each voice's own `price` (served by the platform on every voice row), and its description tells the model to estimate a job from the chosen voice's own price and to describe a voice only from the returned fields, naming `styles` as unchecked labels.
- An `INSUFFICIENT_CREDITS` refusal at a positive balance no longer says the workspace is out of credit. It gives the balance and relays the API's reason, for example the credit that calls in progress hold.

## 0.2.78

- `docs.search` hits again have only the fields of the published output schema. 0.2.77 added an `offset` field, and ChatGPT and open Claude conversations refused every search result because their copy of the schema allows no extra fields. The `docs.get` offset is now at the end of each hit's snippet.

## 0.2.77

- `docs.search` and `spekoai://docs/*` now include the speko.com benchmark boards, the benchmarks index and (except on ChatGPT, which names no prices) the speko.com pricing page and site index. The build finds the pages from speko.com's own llms.txt files, and each copy names the date it was taken and its live URL. Search also ranks a doc higher when the query words are in its title or summary, so "text-to-speech benchmark" finds the TTS board.
- On ChatGPT, the docs export no longer includes the two docs.speko.ai pages about Speko's plans (Router markup by plan, and the plans with a commercial license). Other surfaces read them as `spekoai://docs/llms-plans`. ChatGPT also reads every doc without the sentences and table rows that give a Speko plan price, compare Speko's plans, or give a Speko launch rate; a board cell that such a sentence explains shows "—". Bundled speko.com pages no longer carry the site's note to crawlers.
- New read-only tool `docs.get(slug)` returns a bundled doc's full text in pages, for clients that call tools and read no resources. `docs.get("index")` lists the docs.

## 0.2.76

- Serve the Meta Muse domain-verification file at `/.well-known/muse-challenge/<token>` so Muse can verify muse.speko.ai.

## 0.2.75

- A fresh link to a synthesized clip (audio.synthesis.get) now plays in the same audio player as the first answer and shows the clip length and sample rate (#4367).

## 0.2.74

- Add credit opens the credit form directly. Starter offers explain the commercial license and show benefits for the requested task (#4363).

## 0.2.73

- Eligible workspaces can open monthly Starter checkout directly from billing prompts and still access billing settings separately (#4342).

## 0.2.72

- `support.ticket.create`: commercial use of generated audio is now answered as included with any plan, matching docs.speko.ai/audio-rights (#4340).

## 0.2.71

- `support.ticket.create` is not for deleting a workspace the user owns alone: the owner deletes it in dashboard Settings → Workspace (#4335, #4337).
- `audio.synthesize` still points at `voices.list` when the server words a vendor's voice refusal itself ("refused the requested voice") instead of passing the vendor's text through.

## 0.2.70

- The `audio.synthesize` player now plays in ChatGPT. It sent `ui/initialize` but never `ui/notifications/initialized`, and a host sends the tool result only after that notification. So ChatGPT dropped the player 5 s after it loaded ("MCP app initialization timed out"), and the user had no player, although synthesis worked. The player also gives the audio to `<audio>` as a `data:` URL, not a `blob:` URL: the default MCP Apps CSP (`media-src 'self' data:`) blocks `blob:`, so a host that enforces it showed the controls but could not play the clip. The player also tells the host its height, like the other cards (#4282).
- Phone numbers under plans: a workspace with no plan is told it has none and to choose one (`PHONE_NUMBER_PLAN_REQUIRED`), and one at its cap to release a number or upgrade (`PHONE_NUMBER_PLAN_LIMIT_REACHED`); both said "none left to take", and plans can be yearly as well as monthly. `phone_numbers.available.search` and `phone_numbers.create` no longer say every purchase debits credit: a number the search marks `includedInPlan` is free, a monthly plan's extra goes on its invoice, and a yearly plan's extra rents from credit. `receptionist.go_live` says the same: nothing in a free plan slot, and none without a plan where plans are sold. Connector calls with no number of the workspace's own go out from the shared Speko number, except a Pipecat agent's; the first call no longer buys one. After failed automatic setup, the agent quotes the price the search returns instead of saying a number is billed to credit.

## 0.2.69

- Out of credit, the user is sent to the Speko billing page instead of straight to a payment page. The billing page needs a dashboard sign-in. There the user adds credit from $5, and sees the plans where the workspace is offered them. The top-up link in a payment refusal and the link from `billing.top_up_link.create` both open that page (the platform redirects them), and the refusal text, the tool description and the Add credit card now say so. A session that cannot call `billing.top_up_link.create` is given the billing page; it is no longer pointed at `billing.checkout.create`, which itself is unchanged. Every billing page link the server names ends in `?from=mcp`, so the plans there open on the tab meant for MCP users. The ChatGPT host is unchanged: no link, no billing page and no prices.
- Where plans are sold, phone numbers come only with a plan. `phone_numbers.create` and `receptionist.setup` describe the refusals `PHONE_NUMBER_PLAN_REQUIRED`, `PHONE_NUMBER_PLAN_LIMIT_REACHED` and `PHONE_NUMBER_EXTRA_REQUIRES_DASHBOARD`: nothing was ordered, and a retry or a top-up changes nothing, so the agent sends the user to the dashboard. A number's `suspensionReason` can be `plan` (held after the workspace's plan ended). `credits.balance.get` lists `expiringCredits`, the part that came from a plan and when it expires; top-ups never expire.
- The Router's `insufficient_credit` on `audio.transcribe` and `audio.synthesize` no longer sends the agent straight to a top-up: recent requests hold part of a positive balance for a few minutes, so it reads the balance and waits before asking the user to pay. A `provider_error` on `audio.transcribe` says not to resend the same audio again and again (#4166).
- A tool whose action needs a scope the session's grant lacks (such as `credits.balance.get` without `speko:billing`) is no longer listed, so agents stop retrying a 403 in a loop. A language name sent where a code goes (`intent: "English"`) is read as its code; prompt arguments outside their allowed values name the valid ones (#4166).
- `support.ticket.create`: questions the docs answer, such as commercial use of generated audio or numbers for personal verification codes, are answered from the docs, not ticketed.
- Logs are JSON lines with a Cloud Logging `severity`, uvicorn's included (#4166).

## 0.2.68

- Directory phone calls: the opening line says only that the caller is an AI assistant. When the call is actually recorded, the platform adds "This call may be recorded." after that line; when recording is off, nothing about recording is said. Agent prompts carrying the old disclosure rule get the new one: disclose once, never to an automated menu, once to the first live person after a transfer (#4209).
- Emails, 2FA, MCP and package metadata use Speko as the display name (#4142).

## 0.2.67

- A `dictator` profile for Telegram's Dictator assistant, served at `https://dictator.speko.ai/mcp`. It leads with calls placed for the user, then calling from the user's own number (verified caller ID or a bought number), the AI receptionist with a rehearsal call, narration and transcription, the top-up link, auto top-up (card page, read, resume, change) and support tickets: 52 tools. It is a directory profile, so every outbound call opens with the AI disclosure line, and a payment refusal carries the one-tap top-up link. `dictator.speko.ai` is in the default directory host list.
- Agent evals: an attached library scenario runs as an agent test case. `scenarios.create` and `scenarios.attach` say that each attachment adds a test case, test cases and scenario attachments carry `scenario_id` and `test_case_id`, and `agents.evals.update`, `agents.evals.character.set` and `agents.evals.delete` describe the `SCENARIO_LINKED` refusal for a case that a scenario owns.

## 0.2.66

- `sessions.phone.create`: the description gives the shape of a call to a person: firstMessage carries the AI disclosure and the first question, clear answers are final, and accuracy checks stay unspoken. The body description lists `timezone` (IANA). Existing sentences were condensed so every profile stays under the 2,048-byte field cap (#4081).
- `sessions.phone.create`: an inline prompt that reads like a spec sheet (over 1,200 characters, "do not confuse" notes, spelling instructions, a long read-back, or a firstMessage with no question) gets non-blocking `promptAdvice` in the result, ending with the target shape. The call itself is not changed. `SPEKO_MCP_PROMPT_ADVICE=off` turns it off (#4081).
- `phone_numbers.create`: a `PHONE_NUMBER_PAYMENT_REQUIRED` refusal says that buying a number needs one paid top-up of any amount, from $5, until the workspace's business verification is approved. On hosts that show no prices it says that a dedicated number is not available on the current balance or plan and that nothing was charged.
- `audio.transcribe`: a refused signed storage link logs Cloud Storage's error code and the host, never the URL, and an expired link is told apart from other refusals (#4075).
- The handwritten tool list no longer registers the 13 tools that the manifest also registers. Every profile serves the same tools as before, and the startup warnings are gone. Expected 4xx errors log at WARNING without a traceback (#4075).

## 0.2.65

- `calls.recording.get` and `sessions.recording.get`: a recording past Speko's 30-day retention now answers 404 with status `expired`, and the error tells the model the audio was deleted and not to retry. It used to fall through to the wording that suggests checking again.
- `voice_clones.create`: a Google Drive or Dropbox share link is changed to a direct download link before the clip is fetched, as `audio.transcribe` already does. A Drive file that is not shared, or that returns a sign-in page, gets the same sharing guidance as `audio.transcribe`.
- `voice_clones.create` and `voice_clones.provision`: the descriptions state the clip formats MiniMax takes (mp3, m4a, wav), the ElevenLabs 11 MB clip limit, and `VOICE_CLONE_LIMIT_REACHED`. A limit refusal gives the limit and the count used, and names `voice_clones.list` and `voice_clones.delete`.

## 0.2.64

OpenAI plugin review (ChatGPT host):

- `agents.update`, `sessions.phone.create`, `support.ticket.create`, `support.ticket.reply` and `support.ticket.rate` carry `destructiveHint: true`. `support.ticket.get` is no longer read-only, because reading marks the team's replies read.
- The server instructions name only the tools the host serves. The scope sentence follows the host's tool list. The SIP import paragraph appears only on the customer host, and the ChatGPT host has no API-key sentence.
- The ChatGPT host shows no prices, top-up amounts or payment tools. Tool descriptions keep pricing only on hosts that serve a quote, top-up link or checkout tool. Payment refusals on ChatGPT say that the request is not available on the workspace's current balance or plan, and that nothing was charged.
- `resources/list` and `prompts/list` follow the host. The Add credit card (`ui://speko/top-up.html`) is listed only where `billing.top_up_link.create` is served. The ChatGPT host lists no prompts.
- Descriptions use dotted tool names and do not name tools that the host does not serve. `audio.synthesize` says that it takes no reference audio and does not clone a voice.
- On the ChatGPT host, `agents.create`, `agents.update` and `sessions.phone.create` refuse `webhooks` and `turnHandling.onHuman: "hangup"`.
- The AI disclosure opener on directory hosts also says that the call may be recorded. When an agent's greeting already starts with the earlier opener, the server replaces it with the new opener and keeps the rest of the greeting.

Failures from production logs (2026-11-16 to 11-23):

- `audio.synthesize` refused with `ALL_PROVIDERS_FAILED` tells the model to drop the voice or model pin or to choose another provider, instead of "retry".
- Calls to the Speko API have separate connect, read, write and pool timeouts. A failed first connection is retried once, and the error names the exception type. The read timeout of a linked synthesis is 285 s, below the 300 s Cloud Run request limit. A synthesis read timeout says that the server may still bill the request and that the user must confirm a resend.
- The server repairs common argument shapes before validation: `audio.transcribe` with `intent.language`; `audio.synthesize` with string `speed`, `spokenForm` or `intent`, a list for `constraints.allowedProviders`, or `en_US`; `sessions.list` status aliases such as `in_progress`.
- `voices.search` takes `name` (alias `query`), which filters the catalog by voice name or id. This needs the platform release with `GET /v1/tts/voices?name=`.
- `audio.transcribe` of an expired Speko signed link says that the link expired and names the tool that gives a new one.

## 0.2.63

- New `vercel` profile for `https://vercel.speko.ai/mcp`, the host for the Vercel Connect listing that Vercel's eve agents use. Vercel Connect signs in with the user's Speko API key. The profile serves the same tools as `gemini`: phone calls with a price quote first, past-call transcripts and recordings, narration and transcription, and support tickets. Outbound calls get the server-side AI disclosure, as on the other directory hosts.
- `agents.get` and `agents.list` return `stackPreferences.strictProviders`. Set it to `true` with `agents.update` to keep a live call on the providers in `allowedProviders`: Speko adds no voice, transcriber or LLM the agent did not list.
- `sessions.phone.create` takes `body.handoff` (`{to, name?}`, calls without `agentId`): the user's own phone. When the other side asks for the account holder, or needs something only the user can give, the agent rings that number and connects the user to the call. The description tells the model to ask for the number before calling a business about the user's own account, card or booking, and not to ask for other calls. Directory calls with `handoff` default to 30 minutes instead of 5, so a hold queue does not end them. A formatted `handoff.to` ("+998 97 123 45 67") is sent without separators.
- The `sessions.phone.create` description and body description, and the server instructions, fit the 2 KB field cap again.
- The `serverInfo` icons load from speko.com, where the site moved on 2026-11-17 (speko.ai redirects there). In `server.json` the registry title is "Speko" and `websiteUrl` is https://speko.com.

## 0.2.62

- New `gemini` profile for `https://gemini.speko.ai/mcp`, the host for Google's Connected Apps Platform (Gemini app). It serves phone calls with a price quote first, past-call transcripts and recordings, narration and transcription, and support tickets. It serves no tool that creates, changes, deploys or tests a voice agent, because Google's policy bans agent-to-agent interactions, and no purchase, billing, delete, knowledge-base or SMS tool. Outbound calls get the server-side AI disclosure, as on the other directory hosts.
- `voices.list` no longer names `agents.create` in its description, so hosts that do not serve agent tools never point the model at one.

## 0.2.61

- `audio.synthesize`: the examples name Inworld and Soniox instead of ElevenLabs, and the description says ElevenLabs runs on Speko's key only after the workspace's first top-up. A request for ElevenLabs only from a workspace on free credit gets `PROVIDER_REQUIRES_TOP_UP` with the one-tap `topUpUrl` and the fact that the same request without the ElevenLabs pin, voice and model is served by another provider.
- `phone_numbers.verified_caller_ids.list`, `.start`, `.confirm` and `.release` (customer and muse profiles): verify a US or Canadian number the user already has, such as a mobile or office line, with a code sent to it by text or voice call. Once verified, `sessions.phone.create` accepts it as `from` for one year. Start, confirm and release need an OAuth sign-in as a workspace owner or admin; `.list` also works with an API key. A workspace that has never topped up gets `VERIFIED_CALLER_ID_PAYMENT_REQUIRED` with the one-tap `topUpUrl`.

## 0.2.60

- `sessions.phone.create` says a workspace with no number usually calls from a shared Speko caller ID (US and Canada only) instead of buying one. The description used to say the call dials from an owned or auto-provisioned number.
- `sessions.phone.create` lists `idleRePrompts` among the per-call fields; the platform now honours it on phone calls.

## 0.2.59

- `agents.create` on the directory profiles (ChatGPT, muse) keeps `runMode: "cascade"` when the caller sends it. Before, every directory create was switched to speech-to-speech on `openai:gpt-live-1`, and simulated test calls on that agent failed with 409 `S2S_EVALUATION_UNSUPPORTED`. A create that sends no `runMode`, or `runMode: "s2s"`, still gets GPT-Live.
- `agents.update` is on the ChatGPT profile, so an agent created in ChatGPT can be changed there, including its run mode. On the directory profiles an update that names an s2s model gets `openai:gpt-live-1` in that slot, as a create does.
- `agents.test_call` refused with 409 `S2S_EVALUATION_UNSUPPORTED` now says to switch the agent to cascade with `agents.update` (or in the dashboard) and retry, or to test a speech-to-speech agent with a real phone call.
- `sessions.transcript.get` describes who spoke each caller turn on calls with speaker labels on (`speaker`: S1, S2, …; `speakerSegments` when one turn holds several voices).

## 0.2.58

- `audio.synthesis.get` also returns the stored clip as an MCP `audio` content block to Cowork and Claude Code, for clips up to 8 MB. An agent whose sandbox cannot reach the download link's host gets an earlier clip as a file, with no new synthesis and no new charge. All other clients get the same result as before, and the server does not read the clip for them.
- `audio.synthesize` attaches the `audio` content block for clips up to 8 MB (was 5 MiB) for Cowork and Claude Code. For a clip from 5 MiB to 8 MB that has a download link, these clients get the block without `audio_base64` in `structuredContent`, because two copies exceed the 16 MB that Claude Code reads; the bundled player then offers the link. Clips up to 5 MiB keep both. A clip from 5 MiB to 8 MB with no link (Router and streamed results) keeps `audio_base64` and gets no block, as in 0.2.57. For a clip above 8 MB the result text for these clients says that the clip is not attached and that a clip of up to about 2.5 minutes of speech is.
- The server logs `audio_block_attached` (tool, client, bytes) each time it attaches a block.

## 0.2.57

- `audio.synthesize` also returns the clip as an MCP `audio` content block to Cowork and Claude Code (`x-anthropic-client` is `Cowork` or `ClaudeCode`, or `clientInfo.name` is `claude-code` when the client sends no such header). Cowork gives its agent only the `content` blocks of a result, not `structuredContent`, so the agent no longer received `audio_base64`, and some Cowork sandboxes cannot reach the download link's host. Claude Code saves the block to a file and gives the agent the path. The block repeats `audio_base64`, so these clients get a response about twice as large. It is added for clips up to 5 MiB (about 109 s of 24 kHz WAV), because Claude Code does not read an MCP response above 16 MB; a larger clip keeps the result it had before. All other clients get the same result as before.

## 0.2.56

- `audio.synthesis.get` (default, customer, ChatGPT, muse and Replit profiles; not the Anthropic directory connector): returns a fresh 15-minute link for an earlier `audio.synthesize` result by its `synthesis_id`, without synthesizing or billing again. Audio is kept about 24 hours. `audio.synthesize` results now carry `synthesis_id` and say to use this tool when the link has expired.
- `sessions.phone.quote` (default, customer, connector and muse profiles): checks a call before it is placed, without dialing or spending credit. Returns whether the workspace can call the number now (`ready`, `free_call`, `top_up_required`, `insufficient_credits`, `spending_cap_reached`, `not_allowed`), the estimated price per minute, the smallest top-up that unlocks the call, how long the balance lasts and, when money is needed, the one-tap `topUpUrl`. Not on ChatGPT.
- `sessions.phone.create` refused for payment (`DESTINATION_REQUIRES_CARD`, `INSUFFICIENT_CREDITS`, `PHONE_NUMBER_PROVISIONING_CREDITS_REQUIRED`, `PHONE_NUMBER_CARD_REQUIRED`) says the call was not placed and nothing was charged, and hands back the call's arguments so it is retried unchanged after checkout, without asking the user again.
- Voicemail notice, off by default (`SPEKO_MCP_VOICEMAIL_NOTICE`). When on, a `sessions.phone.create` result for a call placed without an `agentId` gets one line saying that if someone calls the Speko number back and no agent answers it, they can leave a voicemail, and Speko emails the recording and transcript to the workspace's owners and admins. Where the session can call `phone_numbers.update` (customer and muse hosts) the line adds that `voicemailGreeting` changes the greeting. Shown at most once per organization per server process every 7 days; failed calls and calls with an `agentId` get nothing. Each shown notice logs an `mcp_notice_exposure` record.

## 0.2.55

- `billing.top_up_link.create` (customer, connector, muse and the default profile): returns a one-tap payment link for the workspace, where the user picks the amount from $5. Creating it moves no money. On hosts that render MCP Apps the result is an Add credit card (`ui://speko/top-up.html`) whose button opens the link through `ui/open-link`. Not on ChatGPT, Replit or builder.
- Every payment refusal reads the same on every tool, handwritten or manifest-generated: `INSUFFICIENT_CREDITS`, `DESTINATION_REQUIRES_CARD`, `PHONE_NUMBER_PROVISIONING_CREDITS_REQUIRED` and `PHONE_NUMBER_CARD_REQUIRED` state the cause, then the one-tap `topUpUrl` where the host allows it. Without a link they name `billing.top_up_link.create`, `billing.checkout.create` or the billing page, whichever the session can use. On ChatGPT no payment link or billing URL is given.
- Billing text states facts and names tools instead of telling the assistant what to say, in line with the Anthropic directory review rules. This covers the out-of-credit message, the `credits.balance.get` text at $0 or below, and the spending-cap step. No amount is suggested.
- Add credit button experiment: on the customer, connector and muse hosts, half of organizations (stable hash of the organization id, the same hash the server logs as `paywall_arm`) also read that `billing.top_up_link.create` shows the refusal's link as a button.
- `sessions.phone.create` no longer says a first call buys a dedicated US number (calls usually go out from a shared Speko caller ID), no longer calls itself the highest-error tool, and states the US and Canada free-credit rule, the one free call abroad, the $5 unlock and the per-minute price.
- Server instructions: the support-ticket line names "a billing issue beyond credit" instead of any billing problem, so a refusal for credit is not sent to support.

## 0.2.54

- 402 `DESTINATION_REQUIRES_CARD` with a one-tap `topUpUrl`: on the connector, customer and muse hosts the next step gives the user that link (a payment page where they choose any amount from $5), says not to buy a phone number because it does not unlock the call, and checks `credits.balance.get` after they pay. The link is kept only when it is https on the dashboard host. ChatGPT, other hosts, and refusals without the field keep the previous step.
- `sessions.phone.create` says when a call was the workspace's one free call abroad (the response's `freeCall`): it ends after 2 minutes, and later calls abroad need one top-up.
- Read-aloud call offer experiment, off by default (`SPEKO_MCP_READ_ALOUD_OFFER`). When on, an `audio.synthesize` result for a claude.ai client gets one line saying Speko can read it on a call to the user's own number or call a business for them, for half of organizations (stable hash of the organization id); the other half is a holdout. Each eligible call logs an `mcp_experiment_exposure` record with the organization, arm and client.

## 0.2.53

- `voices.search` (builder, Replit and builder-only profiles): search the voice index across every TTS vendor by `vendor`, `language`, `gender` and `accent`, the same list as `GET /v1/tts/voices`. `voices.list` now points ElevenLabs voice discovery at it (#3607).
- Billing blocks offer a checkout link. On the customer and muse hosts with an OAuth sign-in, the next step for 402 `INSUFFICIENT_CREDITS`, `DESTINATION_REQUIRES_CARD` and `PHONE_NUMBER_PROVISIONING_CREDITS_REQUIRED`, and the `credits.balance.get` text at $0 or below, tell the agent to ask the user for an amount ($5 to $10,000), call `billing.checkout.create`, and give the user the url, with the billing page as the fallback. After the user pays, the agent checks `credits.balance.get` before it runs the tool again. Other hosts and API-key sessions keep the billing page; the out-of-credit message there is unchanged.
- 402 `DESTINATION_REQUIRES_CARD` no longer says that adding credit does not clear it. One top-up of any amount, or a card saved for auto top-up, unlocks the country.
- 402 `SPENDING_CAP_REACHED` says that adding credit does not clear it and names `billing.spending_cap.update`, instead of the generic retry step.
- `GET /` is a setup page instead of a redirect to the docs: the host's MCP endpoint, how sign-in works, the public docs endpoint (the bare origin), the installer and a snippet per client. It stays a 200 page.

## 0.2.52

- `voice_clones.create`, `voice_clones.list`, `voice_clones.provision` and `voice_clones.delete` (customer profile): clone a voice from a public recording link and get the provider voice id to pass to `audio.synthesize`, the same as the dashboard's Voices page. Not served on Muse or the directory hosts (#3491).
- Tool arguments with an unambiguous wrong shape are repaired before validation instead of rejected: body fields sent at the top level of a `body` tool (`audio.synthesize`, `sessions.phone.create`, `agents.update`) are wrapped into `body`; a flat tool given a `body`/`path`/`params` wrapper (including a JSON string) is unwrapped; camelCase/snake_case twins (`agentId` -> `agent_id`, `sessionId` -> `session_id`) and a bare `id` for the one required `*_id` argument are renamed. Only an undeclared key is moved onto a declared argument the caller did not send, so conflicts still fail validation.
- Required-idempotency actions get a fresh idempotency key per invocation. The key hashed the JSON-RPC request id, which restarts on every stateless connection, so a repeated `billing.portal.create` / `billing.checkout.create` / `integrations.connect` replayed an earlier execution and answered 409 `ONE_TIME_SECRET_NOT_REPLAYABLE`.
- `capabilities.describe` on a tool this server already lists returns that tool's input schema instead of 404 `ACTION_NOT_FOUND`.
- Clearer next steps: 402 `DESTINATION_REQUIRES_CARD` says to add a card (it used to say to retry); an unknown synthesis voice points at `voices.list`; a synthesis provider stall says retry once, then route around the provider; 422 `BUILTIN_CONFIG_INVALID` shows the `transfer_call` config shape; a private Google Drive link says the owner must share it before the same link can work. Router-served synthesis errors carry the same next steps as Platform ones.
- Descriptions: agent and phone-call tools say never to send `endCall` (always on; `{enabled: false}` is a 400); `agents.tools.create` documents builtin `config` for `transfer_call` and `search_knowledge_base`; `audio.synthesize` says to take `voice` from `voices.list`.
- `phone_numbers.available.search` caps `limit` at 50 (Platform's maximum) and accepts country names; `sessions.phone.create` strips spaces, dashes, dots and parentheses from an E.164 `to`.

## 0.2.51

- `phone_numbers.available.search` takes optional `country` (`US` | `CA`) and `state` (US state or Canadian province code). Without `country`, a Canadian area code such as 519 or 416 now searches Canada instead of returning US numbers (#3314).
- `phone_numbers.sip_connections.create` takes `inbound_auth` (`digest` | `ip_allowlist`) and `inbound_allowed_addresses`, so carriers that can't answer a digest challenge (for example voip.ms SIP URI routing) can be accepted by their signaling IPs (#3289).
- Agent and phone-call config accept `ringTimeoutSeconds` (20-45) for outbound calls (#3293).

## 0.2.50

- `agents.tools.create` lists the four builtin tools (`search_knowledge_base`, `transfer_call`, `end_call`, `send_sms`) and says there is no builtin web search; anything else is a `webhook` or `custom_code` tool. The server now rejects an unknown builtin name with 422 `BUILTIN_UNKNOWN` (#3273). Migration guidance names the same builtins.
- `phone_numbers.sip_connections.create` takes optional `fromUser`, `callerIdHeader` (`none` | `p-asserted-identity` | `p-preferred-identity`) and `dialFormat` (`e164` | `e164_without_plus`) for carriers that identify the account by the SIP From user (#3276).

## 0.2.49

- `support.ticket.rate` rates how the Speko team handled a resolved ticket: `score` 1-5 and an optional `comment` on what could have been better. It returns 409 `SUPPORT_TICKET_NOT_RESOLVED` while the ticket is open, and rating again replaces the earlier rating. It is served wherever `support.ticket.reply` is. The `SUPPORT_TICKET_RESOLVED` warning asks the agent to rate once a ticket is resolved, and `support.ticket.get` returns the `rating`.

## 0.2.48

- `sessions.end` is marked destructive (`destructiveHint: true`) on every profile: it hangs up a live call, which cannot be undone. `capabilities.search` and `capabilities.describe` report its effect as `destructive` (was `execute`). Scopes, principals, idempotency and the profiles that serve it are unchanged.
- The `mcp` SDK is 2.2.0 (was 2.0.0).

## 0.2.47

- Customers can bring their own carrier and number from chat. `phone_numbers.sip_connections.create` adds a carrier connection (host, port, transport, directions, SIP digest login) and `phone_numbers.import` attaches a number the customer owns to it, the same steps as Phone Numbers > Import number in the dashboard. Neither needs the SIP gateway or a support ticket. Both are served on the customer host only. The SIP password is a declared secret: Platform redacts it from the stored execution and no tool returns it; results say only `has_auth_password`.
- `phone_numbers.sip_gateway.get`, its `SIP_GATEWAY_DISABLED` error, `support.ticket.create` and the server instructions say that bringing your own carrier or number needs no gateway enablement and no ticket, and name the import path. Five tickets asked support to enable the gateway for exactly this.

## 0.2.46

- `setup.connect` takes no input. The card opens on the first client's tab (Claude Code) and the text reply lists every client's steps; the `client` argument and the `selected` result field are gone. A call that still passes `client` is rejected as an unknown argument.
- `docs.search` `limit` reads "How many docs this call returns, best match first. Fewer come back when fewer docs match."

## 0.2.45

- `docs.search` `limit` and `setup.connect` `client` describe what the value means and does, not how big to make it or when to leave it out; the schema already carries the bounds, default and optionality. The `client` description is also corrected: the card opens on that client's setup and the text reply lists only its steps (it said the setup was "shown first", but the order never changes). A test keeps constraint wording out of the public tools' constrained inputs.

## 0.2.44

- The public docs endpoint presents the same identity as `/mcp`: title "Speko" (was "Speko Docs") and one shared description, "Make and take phone calls with voice agents, transcribe audio, and turn text into speech from one Speko account. Build and test agents and manage phone numbers."
- The public docs endpoint has a "Connect Speko" card. Its read-only tool `setup.connect` returns the hosted endpoint, the `npx @spekoai/mcp@latest init` installer, how sign-in works, and a ready-to-paste setup snippet for Claude Code, Codex, OpenCode, Cursor and other clients, taken from the MCP quickstart. In an MCP Apps host the result renders in `ui://speko/connect.html`, a self-contained card with client tabs and copy buttons that loads nothing from the network. Text-only hosts get the same steps as text. `/mcp` does not list the tool or the card.
- `docs.search` `limit` describes how to use it (keep it small for a targeted lookup, raise it to survey a topic) instead of how many results it returns.

## 0.2.43

- Both MCP endpoints identify as `speko` in `serverInfo`, with a title ("Speko", and "Speko Docs" for the public docs endpoint), a description, `websiteUrl` https://docs.speko.ai and the speko.ai icons. `serverInfo.version` is this package's version; it used to report fastmcp's (4.0.0b3).
- Browser MCP clients can connect. Every MCP host answers CORS preflights and exposes `WWW-Authenticate` and `Mcp-Protocol-Version`. A preflight to `/mcp` used to get a 405, and a browser could not read the 401 challenge, so OAuth from a web client (Manufact's catalog review among them) never started. Any origin is allowed without credentials; tokens travel in the `Authorization` header, never in cookies.
- `docs.search` describes what `limit` means instead of repeating its bounds, and its result fields say what each value holds: the doc kinds, example package names, and that scores compare only within one response.

## 0.2.42

- `GET /` on every MCP host answers 200 with a page that forwards browsers to the MCP quickstart, instead of a 307 to it. The host's origin is the audio player's `openai/widgetDomain`, and Manufact's `view-domain-responds` check failed on the redirect. `POST /` still serves the public docs MCP.

## 0.2.41

- The `audio.synthesize` player declares what ChatGPT needs to accept an app with UI for submission. The resource carries `openai/widgetDomain` (the deployment's origin, taken from `SPEKOAI_MCP_BASE_URL`) and `openai/widgetDescription`, and the tool carries `openai/toolInvocation/invoking` and `invoked` status text, also sent as a nested `openai/toolInvocation` object, the shape Manufact's publishing checklist describes. `_meta.ui.domain` stays unset, because Claude accepts only its own hashed `claudemcpcontent.com` value there and refuses to render the app otherwise.
- The `agents.test_call` description is shorter: it was 2,266 bytes, over the 2,048-character cap Claude Code applied before v2.1.296. It keeps every polling and recovery rule. A test now holds every tool description and the server instructions to 2,048 bytes on every profile.
- `support.ticket.create` and the server instructions limit tickets to problems with Speko itself, never the assistant or another product. The agent shows the user the exact summary and details and gets their yes before sending.
- The `sessions.create` and `agents.update` body descriptions say when the keypad tool arms on outbound calls: when answering-machine detection or the menu wording identifies an automated menu, or, with profile `ivr`, when AMD ends without a human verdict. It never arms with `telephony.amd` disabled.

## 0.2.40

- Output schemas accept fields the manifest does not list yet. Clients validate structured content against them, and Platform ships first: since Platform added `ticketUrl` on 2026-10-12, `support.ticket.create` stored the ticket but every client reported the call as failed.
- Support tickets are conversations. `support.ticket.list`, `support.ticket.get` and `support.ticket.reply` read the team's replies and answer them; `support.ticket.create` returns `ticketUrl`, the dashboard page for the ticket. Tickets carry a `stage` (sent, in_review, replied, resolved) and a timeline. While a reply is unread, Speko tool results carry a `SUPPORT_REPLY_UNREAD` warning telling the agent to pass it on.
- Graph test results report `heardBy` (content or timing).
- The client classifier tells Grok Bot apart from Cursor.

## 0.2.39

- Platform relays forward the MCP client's own `clientInfo` (name, version, title), read from each tool call's `_meta`, and Anthropic's `x-anthropic-client` header, as `X-Speko-Client-Info-*` and `X-Speko-Anthropic-Client`. A header is absent when there is no value. The client classifier mirror moves to `execution-client-v2`, which recognizes Cursor's cloud agents and Grok.
- `audio.synthesize` returns a 15-minute download link to a WAV file, which hosts without the audio player (Cursor agents, Codex) can open and `audio.transcribe` accepts as `audio_url`. Base64 audio is still included for clips up to 8 MB; longer clips come back as the link only. On API-key sessions, the Router serves only text short enough to fit inline, as WAV; longer text goes to Platform for a link.
- `audio.transcribe` returns the server's `warnings` ahead of the text, with each warning's readable `message`, so a cut-short transcript or a dropped parameter is visible to the agent.
- `sessions.list` takes `agent_id` like every other tool; `agent` still works.
- Text with no letter or digit is no longer sent to the Router. Platform rejects it immediately instead.
- Tool errors log one line with the tool, status, code, trace id and a redacted message.

## 0.2.38

- Phone number tools quote the $2/month rental (with the $1 setup fee).
- `usage.summary.get` returns `minutesCost`, `addOnCost` and `minutesBilledSeconds`, and a `chargeKind` per breakdown row, so agents can tell the per-minute call rate from add-ons (telephony, speech-to-speech backend tokens) and free post-call summaries.

## 0.2.37

- Errors that tell the user to contact support now add a `support=` step that points the agent at `support.ticket.create` with the trace id, on every tool and every profile that serves the ticket tool. The server instructions say the same, and the builder profile now serves `support.ticket.create`.
- Call and session tools strip a `phone-` prefix and reject ids that are not UUIDs; builder, audio and recording errors carry clearer next steps.
- SIP gateway upstreams accept `register` (REGISTER to the customer PBX).
- Agent tool descriptions state that every simulated run mocks side-effecting tools by default.

## 0.2.36

- Remove the Muse monthly plan tool (`billing.plan.checkout.create`); Speko billing is pay-as-you-go top-ups and auto top-up.

## 0.2.35

- `agents.update` on directory profiles (ChatGPT, Muse) no longer fills a missing systemPrompt or firstMessage with the disclosure text on a partial update; only fields the caller sends are touched.
- Paid Muse tools state the price and renewal terms; number search shows the Speko retail price ($1 setup + $1/month).
- `agents.test_call` is described as a simulated AI-to-AI call.

## 0.2.34

- Muse serves the full owner surface (everything the customer surface does except API keys, provider credentials, the Router and SIP gateway logins), including the receptionist, integrations, support-ticket and billing actions.
- Drop the Muse US provider pin: Muse calls and transcription route like every other MCP surface.

## 0.2.33

- Add the Meta Muse connector profile with human OAuth billing controls, accurate tool availability, and directory disclosure.
- Include Muse in attribution observation and verification scope.

## 0.2.32

- Add session hang-up and five-minute defaults for ChatGPT and connector calls when no duration is specified.

## 0.2.31

- A 404 from `calls.recording.get` and `sessions.recording.get` now says what to do instead of "retry". A recording finalizes AFTER its call ends -- LiveKit's `egress_ended` lands after `room_finished` -- so the first read always 404s, and `next_step_for_error` had no 404 branch: every one of them came back as `next_step=Retry the Speko MCP request`. On 2026-09-19 one workspace on the ChatGPT harness sent `GET /v1/calls/:id/recording` 1,078 times in 151 seconds, ~14 req/s with 440 of the gaps under 50 ms, while reviewing about 102 test-call recordings; the 30-day baseline for that endpoint is 31 calls/day. Each 404 was a single indexed read averaging 7 ms, so nothing paged -- the cost was a burned context window and a user watching an agent appear to hang. The answer now depends on the lifecycle `status` the route already publishes: a stated cadence (~5 s, ~24 checks, then stop) for `pending`/`uploading`/absent, a hard stop for `failed`/`suppressed`/`discarded`, and a different hard stop when it reads `ready` but the stored object is gone -- which 404s too, because the guard is `status !== 'ready' || !recordingObjectPath`. `RECORDING_DISABLED` and every `*_NOT_FOUND` code get their own answers.

- The client stops discarding the two fields that carry that answer. `middleware/enrich-errors.ts` stamps `retryable` onto every registered code and the recording routes publish the lifecycle `status` beside it, but `_parse_api_error` read only `error`/`message`/`detail`/`code`/`balanceUsd` -- so the client overrode the server's `retryable: false` with "Retry." Both now reach `SpekoApiError` as `retryable` and `resource_status`. `retryable` is consulted only at 404: it is curated for some codes and inferred from the code's category for the rest, so states that do clear on their own ship `retryable: false` -- `EXPORT_BUSY` at 429, `PHONE_NUMBER_PROVISIONING_IN_PROGRESS` and `SOUND_NOT_READY` at 409 -- and acting on it everywhere would tell an agent never to retry a 429. The sessions wording names `recordingStatus` from `sessions.get`, because that serializer is camelCase where `calls.get` is snake_case; the same column, two spellings.

- New tool `agents.test_call.get(agent_id, run_id)`, and `agents.test_call`'s review instructions now work. The dispatch route answers `202 {runId, status:'queued'}` -- the room and session are created by the worker afterwards -- and `result.testCall.agentSessionId`, the id every review step takes, only appears on the run once the call starts. No tool read that run: `evals.get` addresses an *eval*, and a test-call run is created with `evalId: null`, so it could never surface one. The description meanwhile said "Returns immediately with session ids" and told the model to poll `calls.get(agentSessionId)`, an id it does not hold at that point, with no interval and no attempt cap. The new tool is a read over `GET /v1/agents/:id/eval-runs/:runId` (which resolves a run by its own id or by the session it produced), and it ships on every profile that can start a test call -- ChatGPT, builder, Replit -- and is absent from the connector and directory surfaces, which do not expose `agents.test_call` either. A test pins that pairing so the two cannot drift apart.

- The test-call review is now three separately bounded phases rather than one budget. The guidance polled `calls.get` "until the call ends" and then required `recording_status` to read `ready` -- but finalization happens after the call ends, so the last response an agent read still said `pending` and nothing told it to keep looking. A single shared ~24-check budget did not fix that either: at a 5-second cadence that is about two minutes, which one call can spend before the recording exists at all, and the agent would then report "never finalized" for a recording seconds away. So: ~24 checks to see `run.result.testCall.agentSessionId` appear, then a phase bounded by `ttl_seconds` PLUS the ~60 s of startup headroom the worker adds (`withDeadline((ttlSec + 60) * 1000)`, `run-gate.ts:507`) -- bounding it by the session cap alone would quit up to a minute before a legitimate call ends, losing both the transcript and the recording -- then a FURTHER ~24 checks for finalization. Phase one also exits the moment `run.status` reaches `passed`, `failed` or `incomplete` with no session id written: creation failed, the run already carries the reason, and waiting out the budget to say only "the call never started" discards it. `aborted` is deliberately NOT in that list. `run.result` is not append-only -- the worker overwrites it wholesale on timeout, on requeue, and when a run runs out of retries (`queue.ts:225`, `:164`, `:153`), leaving an error object where the pointer was -- so a long call that hits its deadline loses its published `agentSessionId` while the session, transcript and recording all still exist. Reading that absence as "no call ever ran" would strand a finished review behind a timeout notice. Both descriptions now say to record the id on first sight, and `agents.test_call.get` documents the overwrite on the tool that serves the id. For the case where the id was already lost, `agents.calls.list` joins the same three profiles: it filters on `pipelineConfig->>'agentId'` (which the internal session create stamps for a test call, `sessions.ts:1718`), takes a `since`, and already carries `recording_status` — so a recovered call lands straight in the recording phase. The candidate is then IDENTIFIED rather than guessed: that endpoint filters only on agent and creation time, so a concurrent call on the same agent can sort ahead of the one you want, and "newest wins" would report someone else's transcript and recording as this test call's. The join is `metadata.evalRunId` (plus `runKind: 'test_call'`), stamped onto the session at `sessions.ts:1953` for exactly this purpose and published by `calls.get`, because `omitAttributionMetadata` strips only `_speko_attribution`. Two earlier versions of this line were weaker: one named a recovery path builder and Replit did not expose at all, the other sorted by recency. The session id is named with its `run` wrapper, because the route answers `{run: serializeEvalRun(row)}` and a client polling for a bare `result.` key finds nothing. Every one of these is pinned by an assertion on the published description, which nothing covered before.

- Corrects `ttl_seconds`' own description, which promised a default of 180 seconds. No code applies that: the server schema leaves the field optional and the gate worker fills 300 (`aut-session.ts:360`), with the run's deadline at ttl + 60 (`run-gate.ts:507`). It matters more than a stray number now that the polling guidance above tells an agent to size a phase from this cap.

- `phone_numbers.get` and `phone_numbers.list` publish `setupStatus.forwardingSipUri`, the `sip:<E.164>@<host>` address a carrier-imported number must forward inbound calls to. The product asked three times for inbound calling to be pointed at Speko and never printed the address; one customer derived a host from the LiveKit WebSocket domain, wildcard DNS resolved it, and nothing ever reached us to log. Null when the number needs no forwarding, or when the platform has no host configured (#2726).

- A rejected action now names the fields it rejected. `/v1/actions/*` errors nest their per-field reasons under `error.fieldIssues` and their remediation under `error.nextAction`, and the parser returned as soon as it had `error.message` -- so a caller was told `INVALID_GRAPH: The graph failed structural validation.` and never which node or edge, while the reasons sat one key away in the same response. Reported 2026-09-18 by a customer who retried `agents.graph.replace` three times blind, guessing at an undeclared slot and then at an expression edge out of a tool node; the server had named the real cause each time. `agents.graph.replace`'s own description promises "the exact per-field reasons", so the schema was telling the truth about a response the client threw away.

- An agentless directory phone call now rides GPT-Live. `sessions.phone.create` with an `intent` and no `agentId` -- the connector dialing on its own -- stamps `runMode: 's2s'` on the body (`apply_directory_phone_s2s_pin`), and POST /v1/sessions/phone honours a per-call run mode from the same platform release. Until now an agentless directory call had no way to ask for the speech-to-speech route: the run mode lived only on an agent row, so the connector's own dials ran whatever cascade `intent` routing picked. On 2026-09-17 that was ElevenLabs STT, DeepSeek on Baseten and Soniox TTS for two calls to Uzbekistan whose operator expected GPT-Live. A call that names an `agentId` keeps that agent's saved run mode, a body that already says `runMode` is left alone, and an unhostable leg (no OpenAI credential, worker unavailable, self-call) still runs the cascade with `s2s.fallback` on the session timeline -- the same path a speech-native agent takes, never a 4xx.
- Reverses the 0.2.27 language guard (#2693). The directory GPT-Live pin on `agents.create` applied in every language again; `DIRECTORY_S2S_LANGUAGES` and the primary-subtag check are deleted. The operator decision is that directory traffic runs GPT-Live regardless of what `GET /v1/models` lists under `languages.s2s`; a caller who wants the cascade dials an agent saved that way.

## 0.2.30

- `agents.graph.get` and `agents.graph.replace` now describe every node kind an agent may hold. The hand-written mirror of `agentGraphSchema` listed five -- `entry`, `message`, `tool`, `transfer`, `end` -- where core has thirteen, and omitted `globalEdges` along with every per-kind field the canvas writes. A workflow authored in the dashboard with a `note`, `mcp`, `sms`, `code`, `logic_split`, `press_digit`, `extract_variable` or `subagent` node therefore came back through `agents.graph.get` describing itself as something the client was not allowed to send, and because `agents.graph.replace` is a whole-object replace, a read-edit-write round trip dropped the node or looked illegal before it was tried. The server has always accepted all thirteen; only the teaching schema was narrow.
- Authorable is not the same as walkable. `GRAPH_RUNTIME_KINDS` is the shorter list the worker executes today -- entry, message, tool, note, transfer, end -- and publishing a kind outside it is allowed and named in the response, not rejected. The schema description says so rather than leaving the caller to infer it from a refusal that never comes.
- The mirror stays hand-written, because the published manifest is dependency-free on purpose. Nothing made the copy follow the original, so tests in `apps/server`, where both are importable, now pin them together and fail when core gains a kind the mirror does not.
- The MCP client now relays Platform's `hint` -- the remediation sentence `middleware/enrich-errors.ts` writes from the curated registry in `packages/core` onto every coded error. The parser read `error`, `message`, `detail` and `code` and dropped `hint`, so the one field written specifically to tell a caller what to DO never reached an MCP user on any error, while SDK and REST callers received it normally. It is appended to the message unless the message already contains it, because the phone-authorization 403s name their URL inline and would otherwise say it twice (#2721).
- The two phone-scope refusal instructions stop naming a destination of their own and defer to the URL in the message. Platform picks that URL from the calling harness -- the Claude directory page, the ChatGPT plugin page, or the workspace phone-authorization page when it can name none -- so a fixed instruction here cannot know which applied, and "the connector's consent screen" beside a settings URL handed the model two conflicting destinations (#2721).
- Corrects a claim this changelog made in 0.2.25 and repeated since: that a scope injected into `ctx.query` by an `/oauth2/authorize` before-hook is discarded by the login redirect. It is not -- Better Auth signs `ctx.query`, not the raw inbound URL, so the edit survives. The comments in `auth.py` said the same wrong thing and now describe what the authorization server actually does for the two directory hosts whose scope lists a portal froze.

## 0.2.29

- `audio.synthesize` now carries `_meta["openai/outputTemplate"]` alongside the standard `_meta.ui.resourceUri`, both pointing at `ui://speko/audio-player.html`. ChatGPT's Apps SDK reference calls its key an alias and says the standard one is read too; the live client disagrees. On 2026-09-16 `openai-mcp/1.0.0 (Codex)` called the tool against `chatgpt.speko.ai`, answered `200`, printed its "Rendered inline audio in chat" card, and never issued the `resources/read` that rendering the widget requires -- a single request for the whole turn. The Apps SDK's own example tool sets both keys, so 0.2.29 sets both.
- A test asserts the two keys resolve to the same URI rather than merely both existing, because the failure this guards against is a widget moving and one pointer being left behind.
- The extension handshake is a separate matter and is not what this release fixes. `initialize` negotiates `2025-11-25` -- the newest entry in the SDK's `HANDSHAKE_PROTOCOL_VERSIONS` -- while `io.modelcontextprotocol/ui` only rides on `capabilities.extensions`, which the SDK strips below the `2026-07-28` era. The 2026 protocol does not use the `initialize` handshake at all, so a host still performing one can never see an advertised extension, and a host that gates rendering on that advertisement will not render regardless of this key.

## 0.2.28

- `audio.synthesize` now carries a bundled MCP App, `ui://speko/audio-player.html`, so a host that implements the extension renders a player for the audio instead of a byte count. The tool returns base64 on `structuredContent` plus a one-line acknowledgment -- `summary_only=True`, because rendering the payload as text would flood the model's context -- which meant the audio arrived and nobody could hear it. The app reads the same `structuredContent` off `ui/notifications/tool-result`.
- The endpoint serves `audio/pcm;rate=24000`: headerless samples no browser will play. The app builds the 44-byte RIFF header they are missing and hands the blob to `<audio>`; anything already in a container (mp3, wav, ogg) is passed through untouched. Verified against a real 91,200-byte synthesis -- Chrome decodes the wrapped WAV at 24 kHz and reports 1.9s, matching 91200 / (24000 x 2).
- The HTML loads nothing from the network, so the resource declares no `csp` domains and no `permissions`; those gate camera, microphone, geolocation and clipboard, none of which playback needs. A test asserts the no-external-reference property rather than the metadata, because a `<script src>` added later would pass every metadata check and still be blocked in the iframe.
- Binding is opt-in per tool through `APP_CONFIG_BY_FUNCTION`, and a host without the `io.modelcontextprotocol/ui` extension ignores `_meta.ui` and still receives the acknowledgment text, so a text-only client is unchanged. The app reaches the surfaces that serve the tool -- the default deployment and the `chatgpt` preset. The Anthropic `connector` preset withholds `audio.synthesize` under that directory's ban on AI-generated audio, so it is absent there for the same reason the tool is.

## 0.2.27

- The directory GPT-Live pin now keeps the routed cascade for a language the S2S catalog does not serve. `GET /v1/models` reports `languages.s2s` as `en fil nb`; the pin applied to every language regardless, so an agent created on the ChatGPT surface in, say, Hindi was stamped `runMode: 's2s'` and pinned to a model with no leg for it. Speech-native agents have no STT/LLM/TTS stack, so the person could not repair it from settings either -- reported 2026-09-15 as "English is good but Hindi is not working properly, I tried changing the setting but the options are limited". The language is matched on its primary subtag, case-insensitively, so `en-GB` and `nb-NO` keep the pin and a body with no `intent.language` keeps it too (Platform defaults that to English).
- The served-language set is hardcoded and dated beside the pin itself, not mirrored from the catalog: both are temporary and meant to be deleted together rather than grown into a Python copy of `packages/core/src/lib/types/api.ts`.

## 0.2.26

- Agents created through a published directory host are now speech-native on OpenAI GPT-Live: `agents.create` stamps `runMode: 's2s'` and pins `openai:gpt-live-1` before the body reaches Platform, in place of the routed STT->LLM->TTS tier the server would otherwise write into `stackPreferences` at create time. Temporary and dated in the source (2026-09-15); the pin replaces a caller-supplied s2s model rather than deferring to it, because every other realtime model in the catalog is provider-direct and a SIP participant cannot fetch an ephemeral vendor credential -- GPT-Live is the one route a phone leg can host (`services/phone-s2s.ts`, where it is already the default for a speech-native agent that pins nothing).
- Scope is narrower than "directory calls", deliberately. `agents.create` exists only on the `chatgpt` surface -- the Anthropic `connector` surface withholds it -- and `sessions.phone.create` carries no run-mode field, so a phone leg goes speech-native because the AGENT row says so. A directory call therefore reaches GPT-Live only when it dials an agent created here; a call to an agent built in the dashboard, or built before this release, keeps that agent's own run mode. Covering those needs an inline run mode on `POST /v1/sessions/phone`, which is a server change and not in this release.
- A `runtime: 'pipecat'` body is left alone: Platform rejects pipecat with `runMode: 's2s'` outright, and a pin must never turn a valid create into a 4xx. The same rule covers the case the body cannot show: `runtime` is an org-level managed setting resolved server side from a feature flag, and POST /v1/agents overwrites the body with it, so an omitted `runtime` says nothing about whether this workspace can host GPT-Live. No endpoint publishes that flag, so `agents.create` sends the pinned body and, on `400 INCOMPATIBLE_RUNTIME_MODE` alone, retries once with the pre-pin body and logs that it dropped the pin. Every other refusal reaches the caller unchanged, and the agent row returned is byte-identical to an unpinned create.

## 0.2.25

- Advertise `speko:phone` in `scopes_supported`, so a connector requests it like every other scope. It was previously stamped onto the grant by the authorization server at `/oauth2/authorize`, which cannot reach a consent screen: when the user has no session -- the normal case for a fresh connector -- Better Auth redirects to the login page built from `ctx.request.url`, the raw inbound URL, so the injected scope is discarded before the browser ever sees it. Every authorization therefore consented to ten scopes, the token came back without the marker, and `POST /v1/sessions/phone` answered `403 PHONE_NUMBER_SCOPE_REQUIRED` with advice to reconnect that could not help, because the next authorization was spelled the same way. Verified against production: the requested scope list matched this list exactly, nine entries plus `offline_access`, and recorded consents carried the same ten.
- This also restores the phone clickwrap. `postLogin.shouldRedirect` triggers the attestation-and-prices screen on the presence of this scope, so with the scope never arriving the screen had never been shown and the consent row it writes was never created -- the second of the two gates on dialing.
- Advertised only where a call can actually be placed. `oauth_resource_scopes()` withholds it from a profile whose surface serves no `sessions.phone.create` -- today the `builder` preset behind v0, Lovable, Bolt and Figma Make. Advertising it there would ask a builder to approve phone access and then route them through the attestation-and-pricing clickwrap, which `postLogin.shouldRedirect` keys off this scope, for a tool that profile does not expose. The predicate mirrors `ToolProfileMiddleware.on_list_tools` branch for branch and is asserted against it, so a profile that gains or loses the calling tool moves the scope with it.
- No new capability. Dialing stays behind both gates: this scope and the workspace phone-consent row. Existing connections keep their ten-scope grants and need one reconnect; a token refresh does not add scopes.

## 0.2.24

- Accept the per-stage vendor fields on `sessions.transcript.get`. Platform now returns `sttProvider`, `sttModel`, `ttsProvider` and `ttsModel` on every cascade turn, naming the STT and TTS vendors that actually served it alongside the LLM already reported in `provider`/`model`. The bundled action manifest pins output schemas with `additionalProperties: false`, so a manifest built before those fields existed rejected every live response with `must NOT have additional properties` and the tool returned a schema error instead of a transcript. Regenerating the manifest is the whole fix; no tool behaviour changes.

## 0.2.23

- A `replit` deployment profile, served at `https://replit.speko.ai/mcp`. Twenty-eight tools, ordered build-time first: `code_snippets.get` leads instead of arriving last, because on the `builder` preset the `agents.list` and `agents.get` output schemas are ~27.9k of a 42.3k-character `tools/list` payload and push the one tool that answers "build me a voice page" past 38k. Measured against a real Replit Agent build that answered "I'll start with browser-native voice so there's no API-key setup" and shipped a page with `webkitSpeechRecognition`, five hardcoded answers and zero calls to any voice provider. The preset also serves the knowledge-base and phone-number paths that `builder` omits, so a builder who ships a voice FAQ and then asks for a knowledge base or a number does not dead-end. Gateway ops, evals, monitors, scenarios, billing, api keys, migrations and every destructive delete stay out. Not a directory profile: `apply_directory_disclosure` overwrites `firstMessage`, and Replit publishes no disclosure rule, so a builder's own greeting is left alone.

## 0.2.22

- One out-of-credit message for every tool and host. When Platform refuses a request with `402 INSUFFICIENT_CREDITS`, the tool error now names the balance, the billing page (platform.speko.ai/settings/billing), who can act, and says not to retry, instead of `next_step=Retry the Speko MCP request` or FastMCP's bare `Error calling tool ...`. `credits.balance.get` says the workspace is out of credit and names the billing page when the balance is at or below zero. `SpekoApiError` carries `balance_usd` next to `code`, and Platform bodies relayed by the Router are recognised.

## 0.2.21

- Preserve separate invocation and downstream request identities across concurrent tools. Optional attribution receipts use a bounded background writer, retain completion time, and report dropped records without raw user agents, tool arguments, or results. Enable receipts with `ATTRIBUTION_ENABLED=true`.

## 0.2.20

- audio.transcribe now converts Google Drive and Dropbox share links to direct downloads, refuses web pages (a private Drive file answers with the one sharing step to take instead of an empty transcript), reports an empty completed transcript as no_speech, and never echoes URLs or resolved addresses in errors or logs.

## 0.2.19

- Shorter, directive `phone_numbers.kyb.{get,submit}` descriptions. The first
  live run against a new workspace worked — the call was refused, the caller
  asked for both fields and would not use the auto-generated workspace name —
  but it printed `collectFromUser`, `complianceAccess`,
  `declarationPrefillSource` and a "why I stopped rather than filing it"
  section before getting to the two questions. The descriptions carried the
  reasoning behind the rules, so the caller relayed the reasoning. They now
  carry the rules only, plus an explicit instruction not to describe the tool's
  output or the policy, and to resume the blocked task after a successful
  submit instead of recapping it.

## 0.2.18

- `audio.transcribe` sends audio to the Speko Router
  (`POST router.speko.dev/v1/stt/transcriptions`) instead of the
  first-generation Platform endpoint, and takes a `word_timestamps` option that
  returns `words: [{text, start_ms, end_ms}]` for subtitles and alignment.
- Two properties of a request keep it on the Platform endpoint, both measured
  rather than assumed: the Router decodes WAV/PCM only, so a call recording in
  another container (Ogg/Opus answers `415 unsupported_media`) stays where it
  works; and the Router authenticates Speko API keys only, so a session holding
  an OAuth delegation token stays there too. A Router refusal Platform can
  serve falls back; a provider error or timeout is raised rather than retried
  on a second backend that would bill the same audio twice.
- Word timings leave the tool in milliseconds whichever surface served them.

## 0.2.17

- `phone_numbers.kyb.submit` requires `speko:write`, not `speko:compliance`. It
  was the only action in the 72-action catalog using that scope, so no
  connector's OAuth grant carried it and the tool answered
  `403 ACTION_SCOPE_DENIED` on every surface. Reproduced against
  `chatgpt.speko.ai` with the exact scope set that connector requests
  (`speko:read speko:write speko:execute`): `kyb.get` executed, `kyb.submit`
  refused. A user who hit the declaration prompt could not get past it.

## 0.2.16

- `phone_numbers.kyb.get` now says which declaration fields the PERSON has to
  state themselves. `collectFromUser` lists them and `declarationPrefillSource`
  says where every prefilled value came from, so an auto-generated workspace
  name ("Ada's Organization") is reported as `organization_name` and stays on
  the collect list: it fills the field but nobody named that business. Only a
  value the person previously declared, or one from a verified business profile,
  comes off the list — and then to be repeated back for correction, not used
  silently.
- `phone_numbers.kyb.submit`'s description now forbids the failure this
  invites: a caller inferring a plausible business name and use case from the
  conversation, showing the attestation, collecting a "yes", and filing a record
  that says nothing about who is calling. Both fields must be the person's own
  words, and a value on `collectFromUser` that they have not stated is a reason
  to stop and ask.

## 0.2.15

- `phone_numbers.kyb.get` and `phone_numbers.kyb.submit` on every surface
  (`mcp.speko.ai`, `anthropic.speko.ai`, `chatgpt.speko.ai`, and the customer
  profile). The business declaration is two fields and an attestation, so it is
  a turn of conversation rather than a form — `kyb.get` returns the prefilled
  business name and the exact attestation text to show, `kyb.submit` records it
  against the version the person agreed to, and buying a number works
  immediately after. Anthropic surface 33 -> 35, ChatGPT 18 -> 20.
- Outbound calling now requires that declaration. `POST /v1/sessions/phone`
  refuses with `PHONE_NUMBER_KYB_REQUIRED` or `PHONE_NUMBER_KYB_SUSPENDED` and
  returns the attestation text with the refusal. Calls from the shared
  caller-ID pool dial from a Speko-owned number, which makes Speko the
  carrier's customer of record, so an undeclared caller put the consent and
  do-not-call exposure on us. `complianceAccess` had been computed for the
  dashboard and enforced nowhere.
- `phone_numbers.available.search` and `phone_numbers.list` stop telling callers
  that verification can only be done in the dashboard. It can be done in the
  conversation now, and the descriptions say so.

## 0.2.14

- The Anthropic connector surface can place a call again. `sessions.phone.create`
  is served on `anthropic.speko.ai` (33 tools, up from 32); every other name the
  MCP Directory enumerated on 2026-08-27 stays withheld. The tool creates exactly
  one outbound call per explicit tool call, against an agent the customer deployed
  through another surface, and `apply_directory_disclosure` already injects AI
  disclosure into the opening line and the system prompt on every directory
  profile, so the person who answers is told before anything else is said. A
  surface that can read the transcript of a call it cannot place is a viewer, not
  a connector. `sessions.create` (a browser session token, inert in a chat client)
  and `agents.test_call` (two synthesized agents talking to each other) stay out,
  as does everything that generates speech on demand or configures an agent.
- New `DIRECTORY_CALLING_TOOL_NAMES` records the deviation explicitly, and
  `DIRECTORY_WITHHELD_TOOL_NAMES` is what assertions about the published surface
  use. `DIRECTORY_REQUIRED_ABSENT_TOOL_NAMES` is unchanged: it stays a verbatim
  record of what the directory team asked for.

## 0.2.13

- `phone_numbers.list` carries the same note, because it is the ONLY phone tool
  on the ChatGPT surface — that profile has neither `available.search` nor
  `create`, so a caller there asking to buy a number had nothing to read at all.
- `phone_numbers.available.search` now explains what searching does NOT get you:
  buying a number is gated on business verification (KYB) that can only be
  completed in the dashboard, and the purchase tool is absent from the Anthropic
  connector surface entirely. Callers were being told "I can't" with nowhere to
  go; the description now names the page that unblocks them.

## 0.2.12

- Fix: tool results now carry their payload in the text content block, not only
  in `structuredContent`. Hosts are not required to feed both to the model and
  several do not — claude.ai web reads text blocks only — so every read tool on
  the published connector appeared to return nothing while every call actually
  succeeded. Claude Code surfaces structured content, which is why neither
  manual testing nor the suite caught it.
- `tool_text.payload_text()` is now the single renderer for both tool families,
  the manifest-generated tools and the handwritten relays, which had drifted
  apart: `SpekoAI/mcp#9` fixed only the former.
- `audio.synthesize` keeps its summary text (`summary_only=True`); its payload
  is base64 audio. Oversized payloads truncate at 100k chars with a marker
  pointing at pagination; unserializable payloads degrade to an acknowledgment
  rather than raising.
- Adds a sweep asserting every advertised tool on the `connector`, `chatgpt` and
  `customer` profiles answers in the text block.

## 0.2.11

- Add twenty contract-backed actions to the `customer` surface, covering the two
  things that were HTTP-only: authoring an agent's execution graph, and running
  the reliability loop end to end.
  - Graph: `agents.graph.get`, `agents.graph.replace`, `agents.graph.seed`.
  - Scenario library: `scenarios.list`, `scenarios.create`, `scenarios.attach`,
    `scenarios.detach`, `scenarios.archive`, `scenarios.runs.list`.
  - Test cases: `agents.evals.update`, `agents.evals.character.set`,
    `agents.evals.delete`, `agents.evals.runs.list`, `agents.evals.generate`.
  - Analysis: `agents.evals.trends.get`, `agents.config_structure.get`.
  - Fix loop: `agents.evals.runs.suggest_fix`,
    `agents.evals.suggest_prompt_fix`, `agents.apply_prompt_fix`,
    `agents.apply_stack_fix`.
- The `connector` surface the Anthropic MCP Directory scans is unchanged at 32
  tools; every action above is `customer`-only.

## 0.2.10

- Cut `agents.delete`, `phone_numbers.delete`, `knowledge_bases.delete` and
  `share_cards.create` from the `connector` profile, taking the Anthropic MCP
  Directory surface from 36 tools to 32. These are not "arming" tools, which is
  why the 0.2.7 cut kept them; they come off for a different reason. A directory
  listing has to be describable in one honest clause, and with three irreversible
  deletes and a public-page creator present the surface could not be called a
  read surface. `phone_numbers.delete` also releases a billed number. Reads of
  all four resources stay, as does `audio.transcribe`.

## 0.2.9

- Bind each hosted tool surface to its deployment instead of selecting it from
  a public `profile` query parameter. Query strings can no longer switch or
  widen a host's tool set.
- Add dedicated bare `/mcp` contracts for `chatgpt.speko.ai` and
  `builder-mcp.speko.ai`, alongside `anthropic.speko.ai`.
- Reject unknown non-empty `SPEKOAI_MCP_DEFAULT_PROFILE` values instead of
  silently falling back to the legacy full surface.

## 0.2.8

- Expose the complete Gateway action catalog through the customer MCP profile.

## 0.2.7

Renumbered from 0.2.6: the `mcp-server-v0.2.6` tag was already on origin,
pointing at `c3556fc3` — the commit production runs, whose package version is
`0.2.5`. Release tags are not moved, so this release takes the next free
number. Tag and package version are aligned again from here.


- Cut every tool that produces synthetic speech, or arms something that will,
  from the `connector` profile published in Anthropic's MCP Directory. The
  profile previously dropped only `audio.synthesize`, on the reading that the
  policy bans generated audio alone; the directory team refuted that on
  2026-08-27 — "in this product, configuring is arming. A deployed agent speaks
  on inbound traffic with no further tool call" — so live-call creation, agent
  create/update/deploy/rollback, agent-tool and knowledge-base writes, and
  phone-number provisioning are now excluded too. `audio.transcribe` and every
  read stay, as the directory explicitly allowed. The surface goes 61 -> 36.
- Add `SPEKOAI_MCP_DEFAULT_PROFILE`, the profile served at bare `/mcp` on a
  deployment. A query parameter was the wrong place for a policy boundary: the
  directory record listed us as `https://mcp.speko.ai/mcp` and scanned that, so
  `?profile=connector` was never applied and the review found the full surface
  behind a listing that said otherwise. A deployment default cannot be dropped
  by a URL rewrite, a CDN rule, or a retyped listing field. There is
  deliberately no `?profile=full` opt-out, and an unset variable leaves the
  default surface byte-identical for existing clients.

## 0.2.5

- Expose the read-only docs MCP at POST / for origin-normalizing discovery clients.

## 0.2.4

- Expose an unauthenticated, read-only documentation MCP at /.well-known/mcp for agent discovery.

## 0.2.3

- Restore Cursor and other MCP `2025-11-25` clients on the existing `/mcp`
  endpoint through FastMCP's stateless legacy handshake while retaining native
  MCP `2026-07-28`, POST-only transport, OAuth/API-key auth, and no session IDs.
- Record sanitized legacy-protocol acceptance telemetry for a future
  ecosystem-driven deprecation.

## 0.2.2

- Add the `chatgpt` tool profile (`/mcp?profile=chatgpt`), the 18-tool surface
  published to OpenAI's Plugin Directory. It is a separate preset from
  `connector`, not a reuse of it: `connector` is shaped by Anthropic's
  directory policy, which bans AI-generated audio and so drops
  `audio.synthesize`, while OpenAI bans selling digital goods and any checkout
  path, which removes `phone_numbers.create`, `phone_numbers.available.search`
  and every `credits.*` and `usage.*` read. It borrows two builder-only tools,
  `voices.list` and `models.list`, so a plugin that can speak in hundreds of
  voices can also say which ones exist; `code_snippets.get` stays out.
- Rename `apply_connector_disclosure` to `apply_directory_disclosure`; it now
  fires for every profile in `DIRECTORY_PROFILES`, so outbound calls created
  through either published directory surface disclose that the caller is an AI.
  Direct MCP clients on the default path are still never rewritten.
- Unify Platform and Gateway API key management (#2195).

## 0.2.1

- Fix v4 package metadata and make MCP Nx checks fail closed

## 0.2.0

- Cut over to FastMCP `4.0.0b3` and MCP `2026-07-28` with POST-only,
  JSON-only, stateless requests and no initialization or session identifiers.
- Keep OAuth without MCP-side OAuth state: Better Auth is the external
  authorization server, FastMCP validates MCP-audience JWTs independently on
  every request, and API-key verification remains available for automation.
- Replace OAuth token passthrough with 60-second, API-audience delegation JWTs
  for Platform calls. Remove the old OAuthProxy, Redis, and local credential
  directory.
- Replace Router key tools with scoped `gateway.keys.list`,
  `gateway.keys.create(name)`, and `gateway.keys.revoke(key_id)` Runtime tools.
- Remove legacy protocol handling and the stdio OAuth bridge; modern clients
  use direct HTTP OAuth discovery.

## 0.1.15

- Bring back silent token refresh (SPE-142), opt-in by env so deploying the image without infra prep changes nothing. `SPEKOAI_OAUTH_JWT_SIGNING_KEY` gives the proxy a fixed signing key for its own JWTs; `SPEKOAI_OAUTH_REDIS_URL` moves ALL OAuth state (DCR clients, transactions, auth codes, JTI mappings, upstream tokens, refresh-token metadata) from the per-instance disk store to a shared, Fernet-encrypted, `spekoai-mcp-oauth`-prefixed Redis so it survives restarts and is shared across Cloud Run instances; `SPEKOAI_OAUTH_ADVERTISE_OFFLINE_ACCESS=true` re-applies the 0.1.9–0.1.11 scope work (advertised `offline_access` + `default_scopes` + scope-normalizing `get_client`, now also covering CIMD clients like current Claude Code) so clients receive refresh tokens. Advertising fails closed unless the signing key and Redis are configured — the 0.1.9 "Authorization session mismatch" config can't be redeployed by accident. All three unset → behavior identical to 0.1.12/0.1.13.

## 0.1.14

- Builder tool profile: ?profile=builder serves a 12-tool preset for AI app builders (v0, Lovable, Bolt, Replit, Base44, Figma Make) incl. new voices.list, models.list, and code_snippets.get; default profile byte-identical

## 0.2.52

- Builder tool profile: `/mcp?profile=builder` serves a curated 12-tool
  preset for app builders (v0, Lovable, Bolt, Replit, Base44, Figma Make) —
  reads `docs.search`, `voices.list`, `models.list`, `agents.list`,
  `agents.get`, `agents.preview_stacks`, the `agents.test_call` review
  path (`calls.get`, `sessions.transcript.get`, `calls.recording.get`),
  the new `code_snippets.get` (ready-to-paste web-voice-call +
  session-mint code for nextjs/react/node/python/curl), and writes
  limited to `agents.create` + `agents.test_call`. The default `/mcp`
  surface is unchanged; the three builder-only tools are hidden (and not
  callable) without the query param.

## 0.1.13

- Added new agents.test_call_agent tool

## 0.1.12

- Revert the `offline_access` OAuth-scope work (0.1.9–0.1.11). Advertising scopes pushed sign-in into FastMCP's consent step, which fails with `Authorization session mismatch` on multi-instance / cold-started Cloud Run: the proxy's consent cookies + transaction store use a per-process key with no shared backing store, so the state set at `/authorize` can't be verified at consent/callback when a different instance handles it. Restores the prior `OAuthProxy` config (no advertised scopes) so sign-in works without errors. Clients re-authenticate per session again — the refresh-token feature will return once the proxy has a fixed `jwt_signing_key` + a shared `client_storage` (Redis).

## 0.1.11

- Fully fix `invalid_scope: Client was not registered with scope openid` (0.1.10 was incomplete). `default_scopes` only covers a client that registers with an OMITTED scope; clients that register with an empty (`""`) or partial scope — and clients registered before `offline_access` was advertised — still failed the `/authorize` scope check. Normalize every loaded client's scope to the advertised set in `get_client`, so the advertised scopes are always grantable for new, partial, and grandfathered clients alike (no cache-clearing needed). The scope the client actually requests is still what's forwarded upstream.

## 0.1.10

- Fix `invalid_scope: Client was not registered with scope openid` on OAuth sign-in (regression from 0.1.9). `valid_scopes` only advertises/bounds scopes; it doesn't assign any at registration, so DCR clients that register without an explicit scope (e.g. Claude Code) ended up with an empty registered scope and then failed the `/authorize` scope check for the now-advertised `openid`. Set `default_scopes` so a no-scope registration is granted `openid`/`profile`/`email`/`offline_access` (matching what the client requests and what we forward upstream).

## 0.1.9

- Advertise `offline_access` (plus the standard OIDC scopes) in the OAuth metadata so MCP clients receive a refresh token — clients like Claude Code no longer re-authenticate on every restart (#740).
- `create_agent` always previews and prompts for objective/region instead of applying a silent default; add a `preview_stacks` tool (#721, #722).
- Agent creation drives the whole stack from the live selector / region (#681).
- Centralize transcript reconciliation in `@spekoai/client` and migrate consumers (#694).
- Cross-platform `uv`-guarded nx targets (Windows `cmd.exe`).

## 0.1.8

- Serve the Glama connector manifest at `/.well-known/glama.json` from the hosted MCP origin (moved out of the marketing site), so glama.ai validates against `mcp.speko.dev`.

## 0.1.6

- Inline required/optional JSON body shapes into every write-tool description (`create_session`, `create_phone_session`, `update_agent`, `create_agent_tool`, `update_agent_tool`, `create_phone_number`, `update_phone_number`, `create_knowledge_base`, `create_knowledge_document`, `create_agent_eval`, `build_session_config`), derived from the live server route validators.
- Pre-validate `create_session`, `create_phone_session`, `update_agent`, and `create_agent_tool` bodies with corrective `next_step` errors before any API call.
- Re-register the docs self-serve surface on the authenticated `/mcp` endpoint: `search_docs` tool plus `spekoai://docs/index` and `spekoai://docs/{slug}` resources.

## 0.1.5

- Don't copy over voice id

## 0.1.4

- fix: create agent payload

## 0.1.3

- Rebuild hosted MCP around the authenticated /mcp endpoint and unprefixed operational Speko API tools.

## 0.1.2

- Promote MCP server to production.

## 0.1.1

- Add Retell MCP migration planning and agent conversion tools.
- Preserve Retell prompt metadata, begin messages, voices, LLM models, dynamic variables, post-call analysis, and tool names in Speko migration drafts.

## 0.0.1

- Initial scaffold: FastMCP v3 server wrapping `spekoai.AsyncSpekoAI`.
- Tools: `create_session`, `get_session`, `end_session`, `get_usage_summary`.
- Transports: HTTP and `--stdio` for local development.
