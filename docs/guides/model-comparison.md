# Comparing models

**Playground → Compare** sends one prompt to two to four models at once and shows the answers side
by side, with time to first token, total time, tokens and cost.

1. Choose the models. Turn on **Offer routing policies** to include aliases such as `relay/auto`.
2. Write the prompt. The page shows the most the run can cost.
3. **Run**. Each answer streams on its own, and one can be stopped without the others.

Each answer is a separate request: it counts against your limits and budgets, costs money on real
providers, and has its own entry in the request log. Prompts and answers are not saved. If a
policy fell back, the column says which model answered.

Relay does not say which answer is better, and one run says little about speed. For that, use
**Analytics → Deployments**, which compares recorded requests and marks deployments with fewer than
30 answers.

From code: [`examples/compare_deployments.py`](../../examples/compare_deployments.py).

```bash
cd packages/python-sdk
uv run python ../../examples/compare_deployments.py openai-sim/sim-gpt-small ollama-sim/sim-llama
```
