// The official OpenAI SDK for JavaScript against Relay. Only baseURL and the key change.
// Needs `npm install openai` and RELAY_API_KEY, and RELAY_BASE_URL if Relay is not on localhost:8000.
import OpenAI from "openai";

const base = process.env.RELAY_BASE_URL ?? "http://localhost:8000";
const client = new OpenAI({ baseURL: `${base}/v1`, apiKey: process.env.RELAY_API_KEY });

const stream = await client.chat.completions.create({
  model: process.argv[2] ?? "relay/auto",
  messages: [{ role: "user", content: "Name one use of a token bucket." }],
  max_tokens: 100,
  stream: true,
  stream_options: { include_usage: true },
});
for await (const chunk of stream) {
  process.stdout.write(chunk.choices[0]?.delta.content ?? "");
  if (chunk.usage) console.log(`\n${chunk.usage.total_tokens} tokens`);
}
