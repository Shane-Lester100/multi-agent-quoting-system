<div align="center">

# Multi-Agent Quoting System

**Turns free-text quote requests into priced quotes and booked sales, with every model answer validated**

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)
![Pydantic](https://img.shields.io/badge/Pydantic-2.x-E92063?logo=pydantic&logoColor=white)
![smolagents](https://img.shields.io/badge/smolagents-live%20mode-FFD21E?logo=huggingface&logoColor=black)
![Tests](https://img.shields.io/badge/tests-pytest-0A9EDC?logo=pytest&logoColor=white)
![Context](https://img.shields.io/badge/built-2026-555555)

</div>

On the course's 20 test requests, the system quoted and sold 8 and declined 12 with a reason: 6 for items it doesn't sell and 6 for delivery dates it couldn't meet. A deterministic Python orchestrator drives three agents (inventory, quote and order), and no model answer reaches the ledger until it passes a schema, catalog or label check. This rewrite also adds two guards against a failure in the original run, where a request the customer was told had been declined still booked $270.00 of sales.

## At a glance
| | |
|---|---|
| **Problem** | A paper supplier gets quote requests as free text. Each one has to be read, checked against stock, restocked if possible, priced with a discount in the house style, and then either sold or declined with a reason. |
| **Approach** | A Python orchestrator calls three worker agents with two tools each. The request parser's output must match a Pydantic schema and the live catalog (up to 6 tries, with the error fed back). Mood and discount style come from fixed label lists (3 tries each). Python does all the arithmetic, in integer cents. |
| **Result** | Original 2026 run: 20 requests, 8 quoted and sold, 6 declined as not sold, 6 declined on delivery date. Replaying that run through this rewrite with `--legacy` reproduces every outcome, customer message and balance. |
| **Stack** | Python 3.10+, Pydantic 2, SQLite, asyncio, smolagents (live mode), pytest |
| **Context** | Built in 2026 during Udacity's Agentic AI Nanodegree. Udacity's database helpers and test harness are replaced by stand-ins written from scratch, and the course data by a synthetic catalog. The demo replays scripted model answers, so it runs offline with no API key. |

## How it works
```mermaid
flowchart LR
    A["Quote request"] --> B["Inventory agent<br/>stock snapshot"]
    B --> C["Quote agent<br/>parse and validate"]
    C -->|"item not sold"| X["Decline with reason"]
    C --> D{"Stock covers<br/>every line?"}
    D -->|"no"| E["Order agent<br/>restock within min stock,<br/>cash and supplier date"]
    E -->|"can't deliver or pay"| X
    E --> F
    D -->|"yes"| F["In parallel: quote agent<br/>writes the quote, order<br/>agent books the sale"]
    F --> G["Quote sent"]
```
1. The inventory agent takes a snapshot of every catalog item: units on hand and minimum stock level.
2. The quote agent parses the request into catalog items, quantities and a delivery date. If any item isn't sold, the request is declined. A few-shot classifier labels the customer's mood for the quote's tone.
3. The inventory agent checks stock. If a line is short, the order agent buys enough to cover the order and keep each item at its minimum level. It only buys if cash covers the cost and the supplier can deliver by the customer's date. Otherwise the request is declined.
4. A model labels the discount style of the closest past quote, Python applies the rule, and the model writes the quote in the style of past quotes. The draft must state the totals Python computed. At the same time, the order agent books the sale.

Each worker asks the model which of its tools to run. Two guards are on by default. The orchestrator rejects a tool choice that doesn't match the step before anything runs, and the ledger refuses a sale that stock doesn't cover. `--legacy` turns both off.

## Results

### Original course run (April 2026)
Source: my run log and results CSV from the submission.

| Outcome | Requests |
|---|---:|
| Quoted and sold | 8 |
| Declined: items not sold | 6 |
| Declined: delivery date can't be met | 6 |

| | Start | End |
|---|---:|---:|
| Cash | $45,059.70 | $45,856.10 |
| Inventory value | $4,940.30 | $4,263.90 |
| Total assets | $50,000.00 | $50,120.00 |

**Those closing figures include a phantom sale.** On request 17 the orchestrator asked the order agent to buy stock, and the agent called the sales tool instead. That booked 5 sales lines worth $270.00 while 4 of the 5 items were short, and their stock went below zero. The customer was told the order couldn't be filled, but the sales stayed in the ledger. Two of the items weren't stocked items, so cash rose $270.00 while inventory value fell only $150.00. The run's whole $120.00 gain in total assets comes from goods that never existed.

That's why the guards are on by default. With them on, the wrong tool choice is rejected and the model is asked again. The purchase step then runs and is refused, because the supplier can't deliver by the date, and nothing is booked.

### This rewrite, replayed on the original run
Source: re-checked locally by replaying the original run's model answers through this code with the original course data. That data is Udacity's and isn't in this repo. For the guarded run I supplied request 17's retry answer (`purchase_stock`), since the original never retried.

| Mode | Outcomes (sold / not sold / date) | Customer messages | Closing cash | Closing inventory | Total assets |
|---|---|---|---:|---:|---:|
| `--legacy` (guards off) | 8 / 6 / 6 | 20 of 20 identical | $45,856.10 | $4,263.90 | $50,120.00 |
| Default (guards on) | 8 / 6 / 6 | 20 of 20 identical | $45,586.10 | $4,413.90 | $50,000.00 |

With `--legacy`, cash and inventory also match the original after each of the 20 requests. With the guards on, only requests 17 to 20 differ, each by the phantom sale.

### Demo on synthetic data
Source: `python run_demo.py` in this repo. Lakeshore Paper Co. is fictional, and so are its catalog, quote history and 8 requests. The model answers are scripted: written by hand in the shape of real output, with some deliberately wrong to show each check firing. No model is called.

| Mode | Quoted and sold | Declined: not sold | Declined: delivery date | Closing cash | Closing inventory | Total assets |
|---|---:|---:|---:|---:|---:|---:|
| Default | 4 | 2 | 2 | $9,315.50 | $684.50 | $10,000.00 |
| `--legacy` | 3 | 2 | 3 | $9,337.50 | $684.50 | $10,022.00 |

Both runs open with $9,037.50 cash and $962.50 inventory, or $10,000.00 in total assets. In the default run the checks reject an unknown catalog name, an answer with prose around the JSON, a mood label outside the list, the order agent's wrong tool choice, and two quote drafts (one with the wrong total, one in markdown). In `--legacy` mode, REQ-005 repeats request 17's failure: the sales tool runs during the stock step, $57.00 of sales are booked, and the request is declined anyway.

### The margin problem
My design write-up concluded that the system loses money: it sells at exactly what it pays, and discounts can push the price below cost. The numbers bear that out. Without the phantom sale, total assets end exactly where they started, in both the original run and the demo. Discounts don't show in the books either, because sales are booked at list price. Request 1 was quoted at $60.00 but booked at $65.00, and the demo's quotes total $371.70 against $382.50 booked. I kept list-price booking so the numbers stay comparable with the original. Fixing it is first on the list below.

## Quick start
```bash
git clone https://github.com/Shane-Lester100/multi-agent-quoting-system.git
cd multi-agent-quoting-system
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python run_demo.py            # guards on, scripted model answers, no API key
python run_demo.py --legacy   # guards off, as in the original run
pytest                        # offline test suite
```
Add `--verbose` to print each customer message, or `--out results.csv` to save one row per request.

Live mode is optional. It calls a real model, which costs API credits, and it isn't part of the results above.
```bash
pip install -r requirements-live.txt
export OPENAI_API_KEY=your-key   # read from the environment, never stored
python run_demo.py --live        # optional: OPENAI_MODEL, OPENAI_BASE_URL
```

## Project structure
```text
multi-agent-quoting-system/
├── run_demo.py             # command line: replay or live, --legacy, --out
├── src/quoting/
│   ├── orchestrator.py     # deterministic workflow; quote and sale run in parallel
│   ├── agents.py           # three worker agents, six tools, the tool-choice guard
│   ├── parser.py           # request parser: schema, catalog and date checks, 6 tries
│   ├── classifiers.py      # mood and discount-style labels, 3 tries each
│   ├── quote_writer.py     # pricing, discount rules, quote text check
│   ├── inventory.py        # stock snapshot, stock check, restock plan
│   ├── pricing.py          # integer-cent money and discount math
│   ├── db.py               # SQLite ledger (stand-in for the course helpers)
│   ├── loaders.py          # reads data/ into the ledger
│   ├── models.py           # Pydantic session state and results
│   └── llm.py              # replay backend and live smolagents backend
├── data/                   # synthetic catalog, history, requests, scripted answers
├── tests/                  # pytest suite, runs offline
└── docs/design.md          # design rationale and workflow diagram
```

## Design decisions
- I kept the control flow in plain Python and gave the models narrow jobs: pick a tool, parse, label, write. The orchestrator decides which step comes next, so a bad answer can't skip the stock or cash checks.
- No model answer touches the ledger unchecked. The parser's output must match a schema and the live catalog, labels must come from a fixed list, and a quote must state the totals Python computed. Each failure goes back to the model with the specific error.
- The model chooses the discount style by labelling the closest past quote, and the math is deterministic, in integer cents, so totals reconcile to the cent.
- Agents share typed Pydantic state instead of passing strings. In the course version, serializing results between agents kept failing, and moving to shared state fixed it.
- Writing the quote runs in parallel with booking the sale, because the quote needs several model calls and the sale doesn't depend on them. Both tool choices are checked before either step starts.
- Every model call goes through one interface, tagged by request and task. The demo and tests replay saved answers offline, and live mode swaps in a real model.

## What I'd do next
- Add a markup and book sales at the quoted price, so the ledger shows real margin and no discount can go below cost.
- Run the system as a simulation and give the results to a pricing agent that recommends markups for a second, live run.
- Write each quote and request back to the history tables, so retrieval and the style examples improve over time.
- Tighten item matching with a confidence check. In the original run, kraft paper envelopes were matched to a kraft paper item.

---
<sub>Built by <b>Shane Lester</b>, data analytics director building AI products for pricing, billing and data quality. <a href="https://www.linkedin.com/in/shane-l">LinkedIn</a> · <a href="https://github.com/Shane-Lester100">GitHub</a></sub>
