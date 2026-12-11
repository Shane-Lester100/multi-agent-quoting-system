# Design notes

These notes explain why the system is built the way it is. They are based on the design write-up I submitted with the project in April 2026, updated for this rewrite. The last section lists what changed.

## The problem

A fictional paper supplier receives quote requests as free text. For each one the system has to work out what is being asked for, check stock, reorder if it can, price the order with a discount in the style of past quotes, and either book the sale or decline with a reason the customer can understand. The brief allowed at most five agents and text-only interfaces.

## Agents and tools

I used an orchestrator and three worker agents, each with two tools.

| Agent | Tools | Why it owns them |
|---|---|---|
| Orchestrator | none | Runs the workflow in plain Python and decides which step comes next. It never asks a model what to do. |
| Quote agent | parse the request; write the quote | Both need judgement: matching loose wording to catalog items, reading the customer's mood, spotting the discount pattern in past quotes and matching their tone. I kept the model-heavy work in one agent. |
| Inventory agent | stock snapshot; stock check against the request | Deliberately deterministic. Stock questions have exact answers, so plain helper functions keep the system stable. |
| Order agent | restock purchase; sales booking | All the rules that protect the business sit in one place: minimum stock levels, cash on hand and supplier delivery dates. |

## Workflow

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant I as Inventory agent
    participant Q as Quote agent
    participant R as Order agent
    O->>I: Get inventory
    I-->>O: Snapshot of every catalog item
    O->>Q: Get quote details
    Q-->>O: Items, quantities, delivery date, mood (validated)
    opt An item is not in the catalog
        O-->>O: Decline: not sold
    end
    O->>I: Evaluate inventory
    opt Stock is short
        O->>R: Perform stock order
        R-->>O: Bought, or refused (cash or supplier date)
        O->>I: Evaluate inventory again
        opt Refused or still short
            O-->>O: Decline: delivery date (or cash)
        end
    end
    par Run together
        O->>Q: Get quote response
        Q-->>O: Priced quote text
    and
        O->>R: Perform sales order
        R-->>O: Sale booked
    end
```

## Shared session state

Agents don't pass each other strings. The orchestrator owns one session state per request, held in Pydantic models, and every tool reads and writes typed fields on it: the inventory snapshot, the parsed request, each stock review, the restock decision, the sale and the quote.

I started out passing results back to the orchestrator as serialized strings and deserializing them at the other end. With the agent framework in the middle, that produced a steady stream of serialization errors that were hard to pin down. Managing the state directly removed the problem and made the whole system much more stable.

## Parallel steps

Once the stock check passes, writing the quote and booking the sale don't depend on each other, so they run at the same time with asyncio. I made this choice because the quote step is slow: the framework's tool-calling agents make two model passes per step, and the quote agent's tools make further model calls inside. Running independent work concurrently keeps the main loop moving, and leaves room to add tools and agents later. In this rewrite both tool choices are checked before either step starts, so a wrong choice can't leave a sale without a quote.

## Checking every model answer

No model output reaches the ledger or the customer unchecked.

- **Request parser.** The answer must be JSON that matches a Pydantic schema, and every matched item must be an exact name from the live catalog (or null, meaning "we don't sell this"). If either check fails, the specific error goes back into the prompt and the model tries again, up to 6 times.
- **Mood.** A few-shot classifier, with examples drawn from past requests. The answer must be one of the moods that have at least two examples in the history. It gets 3 attempts, then falls back to neutral.
- **Discount style.** The system finds the closest comparable past quote that mentions a discount (the most expensive one not above this order's total) and asks the model to label it: percentage, rounded total, item level or none. The label is checked against that list, with 3 attempts. Python then applies the rule: 10% off the order, the total rounded down to the next $10, or 10% off the most expensive line.
- **Quote text.** The model writes the quote in the style of past quotes for the same items. The prompt warns that those examples may contain arithmetic errors and should be copied for tone only.

## Restocking rules

- For each line, buy enough to cover the order and leave the item at its minimum stock level: requested quantity plus minimum level minus units on hand, never below zero.
- The supplier's lead time depends on the total units ordered. If the supplier can't deliver by the customer's date, decline.
- If cash doesn't cover the purchase, decline.

One simplification carries over from the original: stock bought for an order counts as on hand the same day. The supplier date only decides whether the order can be met.

## How the original run went

On the course's 20 test requests, the system quoted and sold 8, declined 6 because the items aren't sold, and declined 6 because the delivery date couldn't be met. Spot checks from my write-up, re-read against the run log:

- Requests 1, 4 and 5 were fulfilled, and cash moved by the right amounts.
- Request 5 asked for washi tape, which wasn't in the starting inventory. The order agent bought it, and the sale went through.
- Request 3 asked for A3 paper. It appears in the quote history but isn't in the current catalog, so it was declined as not sold.
- Request 19 needed delivery by April 20. An order that size couldn't arrive until April 22, so it was declined.
- Request 9 is a correction. My write-up said the recycled kraft paper envelopes were rejected as not sold. The log shows the parser matched them to the catalog's kraft paper item, and the request was declined on the delivery date instead (the supplier could deliver April 11, the customer needed April 10). Envelopes aren't kraft paper, so this is a matching weakness worth fixing.
- Request 17 exposed a failure that my write-up missed, described below.

### Request 17: the phantom sale

The orchestrator asked the order agent to perform a stock order. The agent called the sales tool instead. That booked 5 sales lines worth $270.00 while 4 of the 5 items were short, and stock went below zero. The stock check that followed still failed, so the customer was told the order couldn't be filled, but the sales stayed in the ledger. Two of the five items weren't stocked items, so cash rose $270.00 while inventory value fell only $150.00. The original closing figures ($45,856.10 cash, $4,263.90 inventory) include this.

The rewrite adds two guards, both on by default. The orchestrator knows which tool each step needs and rejects any other choice before it runs. The ledger also refuses a sale that stock doesn't cover. `--legacy` turns both off, which reproduces the original numbers exactly.

## Finding: the system loses money

I had aimed to stay as close as possible to how the company quoted in the past. Even so, my write-up concluded that the system loses money, for two reasons. It sells at exactly what it pays, with no markup. And it offers discounts, which can take the final price below cost.

The replay numbers bear this out. Total assets were $50,000.00 at the start of the original run and $50,120.00 at the end, and the whole $120.00 gain came from the phantom sale. With the guards on, the run ends at exactly $50,000.00. Discounts don't appear in the ledger either, because sales are booked at list price. Request 1 was quoted at $60.00, below its $65.00 cost, but booked at $65.00.

What I proposed:

1. Add a simple markup, so every sale at least clears cost.
2. Extend that to a markup strategy across the whole inventory.
3. Better still, run the full process as a simulation and hand the results to a "business analyst" agent that recommends pricing. A second run would use those prices to choose a pricing strategy per request, and that run would become the real purchases.
4. Make better use of the framework's second pass: have each agent explain its result twice, once for the customer and once as an internal note, possibly with a distinct personality. I left this out of scope, as a lower priority than profitability.
5. Write each quote and request back to the database after every session, so history search gets better over time.

## Changes in this rewrite

- **Stand-ins.** The course's database helpers, test harness and data are Udacity's and aren't included. They are replaced by an SQLite ledger written from scratch (money in integer cents, and stock and cash computed from entries as of any date), CSV loaders, a command-line runner and a synthetic catalog.
- **Guards.** The tool-choice check and the stock check on sales are new. `--legacy` turns both off.
- **Tool routing.** Each worker asks the model for a tool name through one short prompt, instead of the framework's tool-calling loop. Every model call then goes through one interface tagged by request and task, so runs can be recorded and replayed offline. Live mode sends the same prompts to an OpenAI-compatible model through smolagents.
- **Failures decline instead of crashing.** A parse that never validates now declines the request instead of stopping the whole run. A request with no comparable discount quote, or no valid discount label, gets no discount. Both cases would have raised an error in the original.
- **Smaller checks.** The parser also rejects a delivery date before the request date, and it requires the null match to be explicit, so a misspelled key can't turn into "not sold". Repeat lines for the same item are merged before the stock check. A quote draft must state the totals Python computed, and after 3 failed drafts a plain template is sent. Mood is classified only after the parse succeeds, since only quotes use it.
- **Equivalence.** I replayed the original run's model answers through this code with the original course data, locally. With `--legacy`, all 20 outcomes, customer messages, and cash and inventory balances after each request match the original. The course data isn't in this repo, so that check can't be re-run from here.
