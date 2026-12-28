// The Responses API through Relay with the official OpenAI SDK: an image, then a streamed tool call.
// Needs `npm install openai` and RELAY_API_KEY, and RELAY_BASE_URL if Relay is not on localhost:8000.
import OpenAI from "openai";

const base = process.env.RELAY_BASE_URL ?? "http://localhost:8000";
const client = new OpenAI({ baseURL: `${base}/v1`, apiKey: process.env.RELAY_API_KEY });
const model = process.argv[2] ?? "relay/auto";

// A grey square of 64 by 64 pixels. For a file: readFileSync(path).toString("base64").
const picture = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAAAAACPAi4CAAAAKklEQVR42u3MQREAAAwCIPsnM5Yh9ttBANKjCAQCgUAgEAgEAoFAIPgeDAQKgLWRjkNPAAAAAElFTkSuQmCC";

const seen = await client.responses.create({
  model,
  input: [{
    role: "user",
    content: [
      { type: "input_text", text: "What do you see?" },
      { type: "input_image", image_url: `data:image/png;base64,${picture}`, detail: "auto" },
    ],
  }],
  max_output_tokens: 200,
  store: false, // Relay keeps no responses
});
console.log(seen.output_text);

const stream = client.responses.stream({
  model,
  input: "What is the weather in Oslo?",
  tools: [{
    type: "function",
    name: "get_weather",
    description: "The weather in a city",
    parameters: { type: "object", properties: { city: { type: "string" } }, required: ["city"], additionalProperties: false },
    strict: true,
  }],
  tool_choice: "required",
  max_output_tokens: 200,
  store: false,
});
for await (const event of stream) {
  if (event.type === "response.function_call_arguments.delta") process.stdout.write(event.delta);
}
const answer = await stream.finalResponse();
for (const item of answer.output) {
  if (item.type === "function_call") console.log(`\nThis program would now call ${item.name}(${item.arguments})`);
}
