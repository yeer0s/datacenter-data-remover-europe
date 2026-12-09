# Replies

Each incoming message is given one class. The class decides what the program does by itself and what goes to a human. A message is also sent to human review whatever its class when sender authentication did not pass, the broker was matched by domain only, or the text shows an injection sign.

| Class | Meaning | Automatic | Goes to the human |
|---|---|---|---|
| `bounce` | the address does not work | marks the contact dead, counts toward the bounce rate | a task to find a working contact |
| `auto_reply` | out-of-office or ticket receipt | nothing; the deadline keeps running | nothing |
| `acknowledged` | the broker confirms it received the request | records it | nothing |
| `extension` | the broker invokes an extended deadline | records the new date if valid | a task if the reason looks wrong |
| `id_request` | the broker asks for an ID document | sends the standard identity-wall reply (no document) | a task to decide |
| `more_info_request` | asks for more details | sends the standard minimal reply if allowed | a task to decide |
| `use_form` | tells you to use a web form | notes the form on `pages/` | a task: a human fills the form |
| `verify_link` | asks to click a confirmation link | never clicks | a task: a human decides whether to click |
| `moved` | another company is the controller | records the new controller | a task to include it |
| `no_data` | the broker holds nothing | closes the access step | nothing |
| `data_provided` | the broker sends the data | stores a receipt, plans the erasure letter | a task to read the data |
| `erasure_confirmed` | the broker confirms deletion | closes the case with a receipt | nothing |
| `refused` | the broker refuses | opens an incident, starts the reminder clock | a task, and a complaint pack when the refusal looks unlawful |
| `unknown` | no rule matched | nothing | a task to read it and set the class |

FIX9: a reply that changes a legal position (`no_data`, `data_provided`, `erasure_confirmed`, `refused`, `extension`) acts on its own only with two different rules in two different sentences. An attachment adds nothing to that count: a short text plus a PDF goes to review. The old rule that one text hit plus an attachment was enough is gone.

A human sets a class with `classify set` (human-only). The agent can see why a message got its class with `classify explain`, and re-run the rules with `classify run`.
