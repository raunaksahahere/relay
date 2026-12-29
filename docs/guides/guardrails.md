# Guardrails: rules on requests and answers

A guardrail is a team's rule about what may go to a model and what may come back. There are none until you add one, under **Control > Guardrails**.
They need the Rust gateway; the Python engine refuses the requests of a team that enforces one.

A team has at most 20 rules. Each is compiled and kept by every gateway, and a list of 200 long words takes about 3 MiB.

Guardrails look for patterns. They do not understand text, so they are a safety net and not a proof that nothing gets through.

## What a rule looks at

| Kind | Finds | Can redact |
| --- | --- | --- |
| Sensitive data | Email addresses, phone numbers, payment cards, IBANs, US social security numbers, IPv4 addresses, API keys and private keys | Yes |
| Words and phrases | Whole words from your list, in upper or lower case | Yes |
| Allowed tools | A tool offered in a request or called in an answer that is not on your list | No |
| Length, links and images | More characters than you allow, `http(s)://` and `www.` links, images | No |

A rule applies to requests, answers or both, and to every endpoint: chat, Responses, Messages and, for requests, embeddings. It reads all text: system
messages, prompt templates, the history, tool arguments and tool results. It does **not** read text inside images, or reasoning that a provider has encrypted.

## Preview first

A new rule is in **preview**: it is evaluated and recorded and changes nothing. The page counts how many requests of the last seven days it would have
changed or refused. **Enforce** it when the finds are the ones you want. **Try it** in the form checks a sample, which is not stored.

When enforced:

- **Redact** puts `[EMAIL]`, `[CARD]` and so on in the place of what was found. The provider never sees the original of a request.
- **Block** refuses with `400 guardrail_blocked`. A blocked request reaches no provider and costs nothing. A blocked *answer* has been generated, so it is charged.
- **Only record** lets it pass.

Some text cannot be rewritten: tool definitions, output schemas, stop sequences, the metadata of a Messages request, and thinking with a signature. If a redacting
rule finds something there, the request or answer is blocked. A rule whose settings the gateway cannot read blocks everything.

## Streaming

What has been sent cannot be taken back. If an enforced rule can redact or block answers, Relay therefore holds a stream until the answer is complete, checks it,
and then sends it. The first words arrive as late as the last ones would have. While it waits, it sends a comment about every ten seconds, as long as the provider
keeps sending, so that proxies do not give up. A blocked stream has status 200 and ends with an error event.

Rules on requests, rules in preview and rules that only record do not hold anything. They see a streamed answer when it is over.

## What is recorded

The request's log has the rule, whether it applied to the request or the answer, the outcome and how many of each kind were found. It never has the text, nor does
the error. If the team stores content, a redacted request is stored as redacted, and a blocked one is stored without content. The metric is
`relay_guardrail_findings_total`, by kind of rule and outcome.

## Where the patterns are wrong

| Pattern | Finds by mistake | Misses |
| --- | --- | --- |
| Email | `user@host.example` in SSH commands and Git remotes, addresses in documentation | "ann at example dot org" |
| Phone | Other numbers grouped the same way, such as part numbers like `555-123-4567` | Numbers without `+` that are not grouped 3-3-4 |
| Payment card | About one in ten random numbers of 13 to 19 digits passes the check digit, if it starts with 2 to 6: order numbers, IDs, timestamps in microseconds | Numbers split over two messages |
| IBAN | Very little: the check digits have to be right | Lower case |
| US social security number | Other numbers in the form `123-45-6789` | Numbers without hyphens |
| IPv4 address | Version numbers with four parts, `127.0.0.1` in code | IPv6 |
| API and private keys | Example keys in documentation | Formats other than Relay, OpenAI and Anthropic, AWS access key IDs, GitHub, Slack, Google, JWT and PEM |

Coding agents send whole files, so email, IP and key patterns find a lot there. Preview such a rule with real traffic before you enforce it.

Anyone who wants to get around a pattern can, for example by spelling a number out. To keep a team's data from leaving your machines, use
`local_only` on the team or a [routing policy](routing.md) instead.
