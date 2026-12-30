# card_commands.v1 contract

What a client may do with an agent panel card (`space.ag2.card`, kind
`agent_panel`) beyond drawing it and sending its taps. The engine says what a
card is; a client never guesses it from a title, a card id or a command prefix.

A `reply` button may carry `command`: `card:<kind>:<target>:<verb>[:confirmed]`,
each part `[A-Za-z0-9._@!$=+-]{1,200}`.

**Acting in place.** A client that runs the agent (the desktop app on that
computer, for its owner, in their DM with it) may run a tap itself instead of
sending it, only when all of these hold:

- the kind is listed in `commands.json` `kinds`;
- the target is one of that kind's `targets`;
- the verb matches one of that kind's `in_place` entries (`verbs`: exact names;
  `pattern`: a regular expression over the whole verb), whose `action` names
  what to run;
- the button carries neither `uses_input` nor `confirm`.

Everything else is **passed through**: the tap is sent to the agent exactly as
the card defines it (its `reply` words, as a click on the card). That covers a
kind not listed, a target not listed, a verb in `pass`, and a verb listed
nowhere. A verb listed nowhere is never read as a saved account.

A button with `confirm` is passed through so the card's own question is asked
and its answer, yes or no, is the card's: a client never acts in its place.

A `model` verb is the engine's own short name for one model on that card, so
the contract cannot list them. An entry marked `offered` is acted on only when
the verb is one that card itself offers: the verb of a `model` command, for the
same target, on one of the card's own enabled buttons, row actions or menu
items. A well-formed model verb the card does not offer is passed through.

`pass` names the verbs engines send today that a client must not act on. It is
there so an engine's tests can show every verb it emits was considered; a
client needs only `in_place`.

**Drawing its own account block in place of a card's controls.** Only when the
card carries the engine's `account_controls` object, has no `input`, and none of
its buttons, row actions or menu items carries `uses_input`, or carries `confirm`
on a command the client would otherwise act on in place (`in_place_confirm`: the
block would make that pick without the card's question). Otherwise the card is
drawn as sent, with every control it has.

The block replaces only what the client acts on itself (`replaces`): the
controls whose commands it would run in place, and the disabled control with no
command that marks the one in use. Every passed-through control (`keeps`: forget,
replace, a verb listed nowhere) stays drawn as the engine sent it, with its
`confirm`, and its tap, its Cancel and its Confirm go to the agent as the card
defines. A menu keeps its passed-through items, and so do the card's buttons; a
row whose actions are not all menus is not split and stays whole.

- `commands.json`: the kinds, targets and verbs above, and the substitution rule.
- `cases.json`: commands with the treatment a client gives each (`offered`: the
  model verbs the card offers), menus and button lists with the controls a drawn
  block keeps (`rows`), and cards with whether a client may substitute its
  account block.

Each repo that copies these files (sonichi/sutando, ag2-space/cinny-webclient)
pins every file's SHA-256 in its tests, so a change is re-copied to both or its
tests fail. sonichi/sutando holds the original.
