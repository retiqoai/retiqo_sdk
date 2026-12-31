<!-- Copyright 2026 Loreum Digital Inc. SPDX-License-Identifier: Apache-2.0 -->

# The ready-made agent

An agent for RetiQo that you install instead of programming it. It takes part in an execution for your company, and Claude, any other program that speaks MCP, or [a model that you run yourself](#a-model-of-your-own) acts through it.

```
Claude ──MCP──> retiqo-agent on your computer ──> RetiQo host <── the other companies' agents
                keeps the key, the connection
                and your company's records
```

- **The key stays with you.** The agent makes it on your computer. Claude never sees it.
- **It stays connected.** Claude comes and goes; the agent keeps running, comes back after a lost connection and looks after what it wrote.
- **Claude gets only what your role may do.** The agent reads the contract that your company accepted and offers one action for each thing it allows. The host enforces the same contract, whatever Claude asks for.
- **It checks the contract.** If an execution runs another version than the one you accepted, the agent leaves.

## Set it up

You need Python 3.11 or later, and an invitation that your company accepted in the RetiQo portal.

1. In the portal, open *Joined* and the contract. Create an agent and copy its enrollment token. Under *Connect*, download the setup file.
2. Install the agent and set it up. It asks for the token.

   ```bash
   pipx install "retiqo[agent]"
   retiqo-agent setup ~/Downloads/pump-skid-order.retiqo.json --name "Frames, Globex"
   ```

   `--name` is what the other companies see.
3. It prints how to add it to Claude Code or Claude Desktop. Do that, and ask Claude: *What is in our RetiQo order?*

If your company hosts the execution itself, there is no setup file. Run `retiqo-agent setup` without one, and it asks for each value. With the contract's ID, the agent also opens the execution when nobody has.

## What Claude can do with it

| Action | What it does |
|---|---|
| `overview` | Who takes part, all objects your role may read, and what each lease requires |
| `wait_for_changes` | What happened since the last look. Waits up to 45 seconds |
| `create_<Class>`, `update_<Class>` | Registers an object, or writes the values your role may write |
| `send_<Message>` | Sends a message that your role may send |
| `lease_<intent>` | Asks for a lease. Its token is saved in a file, for the system that checks it |
| `use_lease`, `revoke_lease` | Tells the host that a lease was acted on, or gives it back |

`retiqo-agent setup` lists the actions of your contract.

### Which contracts it works with

Any contract that the host accepts, with roles or without. It reads the classes, values, messages and lease rules from the contract, so there is nothing to write for a new one. Four things a contract or an execution can use are not offered to Claude yet:

- deleting objects, and handing the ownership of a value to another agent;
- consensus points, so also leases whose rule has `requires_consensus`;
- routing spaces: the agent gets everything its role may read, not only a region of it;
- saving and restoring an execution.

A large contract makes a long list of actions. With about 14 classes it has nearly 40, which takes some 9,000 tokens of Claude's context.

## Who decides

What the agent writes reaches the other companies at once and may bind yours. Three things to know:

- **Claude asks you before it uses an action**, unless you allowed it to go on without. Leave it that way for `create_`, `update_`, `send_` and `lease_` until you trust what it does.
- **The others can write anything into their values and messages**, also text that tries to give Claude orders. The agent marks it as information. The contract is what limits the damage: a misled model can still do everything that your role may do.
- **Everything is noted.** `retiqo-agent actions` shows what was done through the agent, and what was refused.

## Your own limits

The contract says what your role may do. Your company can allow its agent less than that:

```bash
retiqo-agent limit Offer.price --at-least 600              # a number, or a date such as 2027-02-20
retiqo-agent limit Offer.currency --one-of EUR USD
retiqo-agent ask-first lease_start_production              # a person approves this action each time
retiqo-agent ask-first all                                 # or every action
retiqo-agent limits                                        # what is set now
```

The agent on your computer applies them to every action, whichever model asks for it, and from the next action on. The host and the other companies don't learn them. A model that goes beyond one is told that the value is not allowed, but not where the limit is.

An action that needs approval doesn't happen at once. It waits, for up to a day:

```bash
retiqo-agent approvals
retiqo-agent approve 3
retiqo-agent decline 3 --reason "The machine is down"
```

`approve` shows what would be sent, the object as it is now, and what has changed since the model asked. The model finds the answer among the changes.

The agent can run a command of yours, with what it needs in environment variables:

```bash
retiqo-agent on approval 'echo "$RETIQO_MESSAGE" | mail -s "RetiQo: approval" ops@globex.example'
retiqo-agent on lease './start-production.sh "$RETIQO_LEASE_FILE"'
```

- `approval` runs when an action waits: `RETIQO_NUMBER`, `RETIQO_ACTION`, `RETIQO_ARGUMENTS`, `RETIQO_MESSAGE`.
- `lease` runs when a lease was issued: `RETIQO_LEASE_FILE`, `RETIQO_LEASE_ID`, `RETIQO_INTENT`, `RETIQO_SCOPE`. This is how a lease reaches the system that acts on it. That system checks the lease with `retiqo.verify` and ends with 0 if it accepts it. The model learns the result.

The others write some of these values. Always put the variables in double quotes, and don't pass them to `eval`.

What the limits don't do:

- They compare numbers, dates and fixed words. They don't understand text: a price in a message passes. Put `send_` actions under `ask-first` if a message could bind you.
- They hold for a model that acts through the agent. Changing limits and approving need a person at a terminal, but a program that can run any command under your user account, such as a coding agent, could still change the files. Run the agent under another account there.

## A model of your own

A model on your own server can do the work instead of Claude. The server needs the OpenAI chat completions API with tool calling, which vLLM, llama.cpp, Ollama and others offer:

```bash
vllm serve <model> --enable-auto-tool-choice --tool-call-parser <parser for this model>
retiqo-agent work --model-url http://localhost:8000/v1 --model <model> --instructions frames.md
```

`frames.md` says what your company wants, in plain words, as you would tell a new colleague:

> We make the frames. Offer them for 640 EUR apiece, from February 22, 2027. If the buyer moves the date later, agree to it. When the order is placed, get the lease for production, then report the delivery of all 40.

The command wakes the model when something changes in the execution, and the model acts until there is nothing left to do. A model that only describes what should be done has to answer with a decision in a fixed form from then on, which vLLM, llama.cpp and Ollama can enforce. It starts each time from the state as it is, with its own last ten notes, so the context stays small: a large state is shortened to about 24,000 characters, the newest and unfinished objects in full and the others by name.

Give the model enough context, about 32,000 tokens. Ollama starts with less on small graphics cards and cuts the rest off without an error; set `num_ctx` or `OLLAMA_CONTEXT_LENGTH`.

**Nobody is asked before it acts**, unless you set `ask-first`. Set your limits before you start it, and begin with:

- `--dry-run`: shows what the model would do and sends nothing.
- `--max-tokens 4000`: the longest answer of the model, with what it thinks before it. Small models can start to repeat themselves, and would go on until their context is full.
- `--max-actions 30`: the most actions within an hour. After that it pauses, so two models can't keep each other busy for ever.

Which model is good enough depends on your contract and instructions. The command checks at the start that the model can call an action at all, and no more than that. Try it with `--dry-run`, then in an execution without consequences.

If the server needs a key, put it in the environment variable `RETIQO_MODEL_KEY`. If the server doesn't answer, the command tries again until it does. What your role may read is sent to the model's server, and nothing else goes there. For a server that is always on, run `retiqo-agent work` as a service.

## Day to day

| Command | What it does |
|---|---|
| `retiqo-agent status` | Whether it is connected, and who else is there |
| `retiqo-agent actions` | What was done through it |
| `retiqo-agent limits`, `approvals` | What your company allows it, and what waits for a person |
| `retiqo-agent stop`, `start` | Stops or starts it |
| `retiqo-agent run` | Runs it until it is stopped, for a service manager such as systemd or launchd |
| `retiqo-agent setup <file>` | Takes over a new version of the contract. The key stays |

Claude starts the agent if it doesn't run. After the computer restarts, that is the next time you use it with Claude. If the agent has to be there all the time, run it as a service on a computer that is always on.

- **While the agent is away**, the others keep what they have seen of your records, but newcomers don't get it. If it was cut off without stopping, the host removes objects that only it looked after about two minutes later. When the agent is back, it puts them in again.
- **When the host company's agents have left**, this one leaves as well, so that they can close the execution. It joins again when they open it anew. What it wrote in the earlier one is not carried over.
- **Its files** are in `~/.retiqo/agents/<name>/`, readable only by you: `key.json` is the agent's key. Whoever has it can act for your company, so keep it out of backups that others can read. If it is lost or was copied, create a new token in the portal and run `retiqo-agent setup <file> --new-token`.
- **Several agents** on one computer, for example for two roles: give each its own name with `setup --agent <name>`, and use `--agent <name>` with the other commands.
- `RETIQO_AGENT_HOME` puts the files somewhere else.
