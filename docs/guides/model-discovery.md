# Model discovery

Relay can ask a provider which models your key may use. It is a free request that counts toward
the provider's request limits.

- **When:** on **Refresh models**, when you add a deployment, and on a schedule if you set
  **Refresh models every** under **Configuration**. It is off by default.
- **What it stores:** the names, and whatever the provider states: kind, limits, capabilities,
  prices, deprecation. Nothing is guessed from a name.
- **What it never does:** switch a model on or off, change a price, or touch what you set.

## Adding models

Under **Models → Available from the provider**, search and filter, select, set prices and add. A
model the provider does not list can be typed in by hand.

## When the provider changes something

If the list differs from a configured model, the page shows the old and the new value and where
each comes from. Accept the ones you want. A value you set yourself is never proposed for change.

| State | Meaning |
| --- | --- |
| Enabled | Serves requests |
| Configured | Set up, waiting to be switched on |
| Disabled | You switched it off |
| Deprecated | The provider announced its end. It still serves requests |
| Unavailable | No longer in the provider's list. It still serves requests until you switch it off, because lists can be wrong |

A failed refresh keeps the last good list and shows the error. A refresh is possible every ten
seconds, a list holds at most 5,000 models, and a check gives up after ten seconds.

## Prices

| Basis | Meaning |
| --- | --- |
| List | The provider's published price |
| Custom | You entered it |
| Maximum | You know only an upper bound. Charges are marked as estimated |
| Free | Nothing is charged, as on your own hardware |

A price can start at a later time. Earlier requests keep the cost they were charged.
