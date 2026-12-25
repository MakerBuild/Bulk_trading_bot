# BULK delta-neutral bot

Runs hedged cycles across a pool of BULK accounts: every master key you give it
and every sub-account under each of them. Each cycle draws a group from the pool
-- one account opens a position with a resting limit order, and one or more
others take the opposite side of every fill with a market order -- so the group
stays close to market-neutral while it trades. It trades every market switched
on in `settings.yaml`; the defaults are BTC-USD and ETH-USD.

> **Mainnet only. This trades real money.** There is no test network to
> rehearse on. Start with the smallest sizes that the exchange accepts.

---

## Install

1. **Install 64-bit Python 3.12 or newer** from [python.org](https://www.python.org/downloads/).
   Tick **"Add python.exe to PATH"** in the installer — without it nothing else works.
   `install.bat` checks the version and stops with an explanation if it is older.
2. **Install git** from [git-scm.com](https://git-scm.com/downloads), keeping every
   default. `update.bat` needs it, and `install.bat` checks for it before it
   starts. The BULK library itself ships with the bot, in `app/vendor`, so the
   install no longer waits on GitHub to answer.
3. **Get the code.** Unzip the archive you were sent, or
   `git clone https://github.com/MakerBuild/Bulk_trading_bot.git` — they come to
   the same thing, because the zip is a clone. `update.bat` works either way: a
   folder unzipped without git's history is turned into a clone on its first
   update, with your settings, key and state copied to `update-backup` first.
4. **Double-click `install.bat`.** It builds a local environment, installs
   everything, and signs and verifies a test transaction to prove signing works.
   Safe to re-run; it refuses while the bot is running from the folder.

**On a Mac:** install Python 3.12+ from python.org and git
(`xcode-select --install`), unzip, then double-click
**`Mac - Install or Update.command`** — the same file installs and, later,
updates. The first time, macOS asks for **System Settings → Privacy & Security
→ Open Anyway**. In a freshly unzipped folder it offers to copy the settings,
keys and state of a bot folder already on the Mac: drag that folder into its
window. **`Mac - Start.command`** opens the menu and keeps the Mac awake while
the bot runs (on power; a closed lid still sleeps it).

Never done this before? **[ГАЙД_ПЕРЕД_ПЕРВЫМ_ЗАПУСКОМ.md](ГАЙД_ПЕРЕД_ПЕРВЫМ_ЗАПУСКОМ.md)** walks through it
step by step, in Russian, including what to do when something fails.

---

## Set up

**0. Your BULK account**

Sign up through **<https://app.bulk.trade/ref/MAKER>** — open the link, connect
your wallet and deposit USDC. No referral or invite code is needed: the link
carries the referral. This build runs only for accounts that came in this way
(see "access denied" below).

**1. Your private keys**

`install.bat` creates `private_key.local`. Open it and paste your BULK master
account's base58 key below the comment lines — one key per line, nothing else.
Several master keys go on several lines; in `multi` mode every one of them
joins the pool. Order matters a little: the first key is the one the
command-line `transfer` and `create-subaccount` act on by default, and
`single_master` picks a key by its line number.

The file never leaves your machine. Once the bot starts, encrypt it from
**Accounts Management → Encrypt Private Key**; after that the keys are stored
encrypted and you enter a password at startup. All keys go into one encrypted
file, so paste every key you want before encrypting — an encrypted file cannot
be edited by hand.

You only need master keys. A sub-account has no key of its own — it is
created and signed for by its master, and the bot finds every one of them
from the master at startup. Nothing about sub-accounts goes in the settings.

**2. Your settings**

Open `settings.yaml`. Everything you normally change is in the first half:
which markets, which accounts (`mode`), how many groups at once, how much per
cycle, leverage, how long to hold, when to stop, and the safety limits. The
guide's settings table says what each one does. A line left out means the value
in `app/settings.default.yaml`, which is what the code defaults to as well.

Markets are a `markets:` list, one `- symbol: ...` entry each. An older file
with a `legs:` block still works; the log says once that it is the older
spelling. The menu reads `settings.yaml` again before every action, so an edit
made while it is open counts from the next Start -- no restart.

Sizes are in dollars -- `notional_usd: 100` is $100 of whatever `symbol` names,
converted to a quantity at the current price when the bot starts. The size and
the hold can be ranges, `notional_usd: 2000-6000`, `hold_minutes: 0.5-1`, drawn
fresh each cycle.

A misspelled setting is not silently ignored: the log warns about it and names
the nearest real one. A value that is not a number where a number belongs, or
not true/false where a switch belongs, stops the bot with the setting's name.

**3. Accounts with money in them**

A BULK account is created by depositing USDC on BULK itself — the bot cannot do
that for you. Every master key needs at least one sub-account. Once a master
has a balance, create one from **Accounts Management → Create New Subaccount**
and move margin to it from **Balance All Subaccounts**, which evens out margin
inside each master's own tree (a transfer cannot cross from one master to
another).

---

## Which accounts trade: `mode`

```
single         one master and its own sub-accounts (single_master: which key, by line)
multi          every master and every sub-account, in one pool     (the default)
delta-neutral  each master with a random one of its own subs, taker orders only
auto-spread    delta-neutral on the market with the narrowest spread at each new cycle
```

Both modes trade every market switched on; they differ only in who can be on
the other side of a trade. Closing and status always cover every key in the
file, whichever mode is set. With more than one master in play, a group's maker
comes from one master's tree and its hedgers from another's. With one key in
the file the two modes are the same thing.
Switch it from **Configuration → Mode**, or the 🎛 Mode button in Telegram.

### `delta-neutral`: taker orders only

Every group is a master and a random one of its **own** sub-accounts; which of
the two opens, and which way, is drawn per cycle. Nothing rests on the book.
The opener **takes** liquidity with IOC slices, and every fill is hedged at
once on the other account with a market order -- opening and closing alike
(the close is reduce-only on both).

Before each slice the bot reads both sides of the book: the side the opener
takes from and the side the hedge will take from a moment later.

- no slice while the spread is wider than `taking.max_spread_bps`;
- depth is counted only out to `taking.max_slippage_bps` past each touch, and a
  slice is at most `taking.depth_fraction` of the **thinner** side;
- the IOC's limit price is the deepest level the slice needs, never past the
  band -- if the book moved, it fills less, never worse;
- the next slice waits until the last one is filled **and** hedged;
- a slice is at most 80% of `risk.max_net_exposure_usd`: filled, it is
  one-sided until its hedge lands, and a slice over the limit read in that
  moment halted the run as a broken hedge. A limit well under the size makes
  for more, smaller slices -- so keep it above the size of one leg.

Every slice is logged with the spread, the depth on both sides and the
expected give-up. The slice is also capped by the market's
`max_order_notional_usd`.

```yaml
mode: delta-neutral
taking:
  max_slippage_bps: 2.0   # how far past the touch a slice may walk
  max_spread_bps: 3.0     # wait while the spread is wider
  depth_fraction: 0.5     # at most this share of the depth inside the band
  slice_interval_s: 0.5   # least time between two slices
```

### `auto-spread`: delta-neutral on the narrowest spread

Delta-neutral, except that the markets switched on do not decide where it
trades. A run subscribes to the book of every listed market of one kind, and
each new group goes to the one with the **narrowest spread at that moment**
(the deeper of two equal ones):

```
auto_spread.markets: tradfi   stocks and indices only (NVDA, TSLA, MU, ...)
                     crypto   coins only (BTC, ETH, SOL, ...)
                     all      every listed market
```

- a market wider than `taking.max_spread_bps` is never picked; while all of
  them are, no new group opens, and the status says which is narrowest;
- the book has to take the cycle's size quickly: of the markets within the
  limit, only those whose depth inside `taking.max_slippage_bps` takes the
  whole size in 4 slices or fewer are weighed, and the narrowest of them wins.
  If no book is that deep, the one needing the fewest slices does. The status
  shows how many slices a side the chosen market needs;
- a market too thin for one minimum order inside `taking.max_slippage_bps` is
  passed over, and so is one paused for a big move or suspended by the exchange;
- a market switched on under `markets:` (`enabled: true`) trades with its own
  size and leverage there; any other, one switched off there included, trades
  `auto_spread.notional_usd` at
  `auto_spread.leverage`, cut to the market's own maximum;
- each market is sized against the margin on its own, because an account is
  in one group at a time. A market whose minimum order the margin cannot
  carry is left out of the run.

`tradfi:` and `crypto:` are the tickers it may pick from. Put `#` in front of
one to leave it out; add a line for a new listing (a ticker in `tradfi:` also
counts as a stock -- the exchange does not say which markets are). Delete a
whole list to trade every market of that kind the exchange lists, new ones
included. A ticker the exchange does not list is named in the log and skipped.
Size and leverage for one ticker go under `markets:`, as for any market.

Which markets are stocks follows app.bulk.trade's TradFi tab: AAPL, ANT, CRCL,
META, MSTR, MU, NET, NVDA, QQQ, SKHYNIX, SNDK, SOXL, SPACEX, TSLA, US500. VAR,
which the app files under pre-launch, is picked in no mode. A `tradfi:` list
written before a stock was listed leaves that stock out until it is switched
on: it shows as off (⬜) under TradFi tickers.

```yaml
mode: auto-spread
auto_spread:
  markets: tradfi       # tradfi | crypto | all
  notional_usd: 100     # $ per cycle in a market not listed under markets:
  leverage: 10
  tradfi:
    - NVDA
    - TSLA
#   - SPACEX            # left out
  crypto:
    - BTC
    - ETH
```

The same lists can be switched from the terminal menu (**Configuration →
Markets & Accounts → Auto-spread tickers**) and from Telegram (**⚙️ Settings →
🔀 Tickers**, shown in auto-spread mode). A ticker switched off there stays in the file as a
comment (`#   - SPACEX`).

**Close all** and **Status** cover every market an account has a position or an
order in, so auto-spread's markets are closed with the rest.

**Pairs** (`auto_spread.markets_per_cycle: 2`, or ⚙️ Settings → 📏 Size & leverage
→ Markets per cycle): every group trades two markets at once -- the opener long the
one auto-spread ranks first and short the one it ranks second, the sub hedging
each as usual, both opened in IOC slices. Each account then holds two opposite
positions, which offset a move of the whole market, and each market's size is
worked out against half of each account's margin. A pair opens only while two
markets pass the spread and depth rules; its accounts go back to the pool once
both legs have closed.

**Stacking** (`auto_spread.max_mmr`, or ⚙️ Settings → 👥 Groups & stacking →
Stack up to MMR): with every account already in a group, another group opens on the same
accounts -- on markets none of their groups trades -- as long as each account's
margin used, plus the new group's full margin at its leverage, stays within
that share of its equity, e.g. `0.6`. One opens at a time, each once the one
before it has finished opening. The exchange nets opposite positions against
each other, so the margin actually used ends below the estimate. `0` (the
default) keeps one group per pair of accounts. `pool.max_groups` still caps
how many groups trade at once.

Choose it in Telegram with **🎛 Mode → auto-spread → TradFi / Crypto / All**, or
in **Configuration → Mode**. Startup takes a few
seconds longer: every candidate market is priced, and its leverage is set on
every account.

**This mode pays the taker fee on every trade**, both accounts, open and
close — at tier 0 that is 3.5bps of all volume, about twice the fee per $1M of
the maker modes, plus the spread on every round trip. It is the fast mode,
not the cheap one.

Each cycle a group is drawn from the pool: one account that opens, and up to
`pool.max_takers` accounts that share its hedge. Up to `pool.max_groups` groups
trade at once. An account is only ever in one group, because the hedge is
worked out from positions and one position cannot serve two groups' sums.

---

## Run

**Double-click `run.bat`.** That opens the menu:

```
1. Start                  begin trading
2. Active Strategy        what is open right now
3. History                past fills
4. Accounts Management    create/balance sub-accounts, collect to master, encrypt key, erase local data
5. Configuration          targets, markets, mode, accounts, settings, weekly report
6. Close All Positions    cancel everything and flatten
7. Logs                   the end of logs.txt, and where the file is
0. Exit
```

Nothing is submitted until you choose **Start** and confirm live trading.
Ctrl+C at any prompt cancels that action — nothing is saved or sent.

**Configuration** holds everything the Telegram buttons change, so the bot can
be set up without Telegram:

```
1-3. Cycles, burn, volume     the execution target
4.   Markets & Accounts       mode, markets on/off or added, auto-spread tickers
5.   Progress
6.   Mode                     multi / single / delta-neutral / auto-spread (TradFi, Crypto, All)
7.   Accounts on/off          the same switch as 👥 Accounts (excluded_accounts)
8.   Settings                 the same values as ⚙️ Settings: each market's size, max order
                              and leverage, hold time, groups, risk, delta-neutral taking,
                              auto-spread size and leverage, pause on big moves
9.   Weekly report            spend and AURA for one AURA week, like 📅 Weekly report
```

A value is checked the way the bot checks it at startup before it is saved, so
one the bot would refuse leaves the file unchanged. The automatic Saturday
report stays a Telegram switch, since it is sent to the chat.

To check the setup without trading anything, open a command window in the
bot's folder and type:

```
run.bat check
```

If something goes wrong mid-run, **Close All Positions** cancels every order and
closes every account's positions, reduce-only: at market, with resting limit
orders (`flatten --limit`, Telegram **⏳ Limit**), or **by book** (`flatten
--by-book`, Telegram **📖 By book**). By book
closes the way a delta-neutral group exits: each market's longs are paired
with its shorts across accounts and closed in IOC slices -- none while the
spread is wider than `taking.max_spread_bps`, each within
`taking.max_slippage_bps` and `depth_fraction` of the thinner side, and under
80% of `risk.max_net_exposure_usd` -- every fill closed at once on the other
account. What has no partner is closed alone after the pairs. It gives up
after 15 minutes (`--book-timeout`) with the pairs still hedged.

---

## What it does

```
OPEN    the group's maker rests a limit order; every fill is hedged at market
        on the group's other account(s), in fixed shares
HOLD    stays open for hold_minutes, keeping the group balanced
EXIT    the maker closes with a limit order, each fill hedged the same way
```

Then the group disbands and its accounts go back to the pool. The next group
is drawn afresh: accounts, market, size and resting offset.

The run ends when one of your limits in `execution_target` is reached — a number
of cycles (counted as groups started), an amount spent on fees, or an amount
of volume. Fees and volume are counted from fills since the run started.

The bot stops itself if a safety limit in `risk` is breached: too much
one-sided exposure (in total and per group), a position that grew too large,
repeated rejected orders, or a dead market-data connection. That cancels every
order and closes every account.

**One thing worth knowing:** every market sets a minimum order -- $1 on BTC-USD,
$50 on ETH-USD and SOL-USD. A hedge smaller than the floor cannot be sent at
all, so a group can carry up to that much one-sided exposure that no hedge will
remove. That is set by the exchange, not something the bot can tune away.
A position is opened at least a fifth above the minimum where the margin allows,
so that a fall in the price does not leave it too small to close.

---

## Notifications (optional)

The bot runs for hours unattended and can stop itself. To hear about it, put a
Telegram bot token and your numeric id in `settings.yaml` under `telegram` —
token from [@BotFather](https://t.me/BotFather), id from
[@userinfobot](https://t.me/userinfobot). It then reports the start, each cycle,
any stop, and the final summary. Messages are sent in the background, so a slow
Telegram never holds up trading. An http(s) proxy in `proxy.local` is used for
them too; a SOCKS proxy is not, and the log says so.

**Telegram Control** (menu, or `run.sh telegram` / `service.sh` on a server) also
lets you run the bot from the chat. Besides Run, Stop, Close all and Status, it has
**🎛 Mode**, which sets multi, single, delta-neutral or auto-spread (then TradFi,
Crypto or All), and **👥 Accounts**, where
you tap an account to switch it on or off. Both are saved to `settings.yaml` and
apply from the next Run. A switched-off account is listed in
`excluded_accounts:`. It is never drawn into a new cycle, but Close all still
closes it.

**⚙️ Settings** covers the rest of what used to be edited by hand. Its first
screen shows the numbers that matter for the current mode -- spread and
slippage limits, size and leverage, stacking, fee budget, one-sided limit --
and its sections are 💧 Spread & slippage, 📏 Size & leverage, 🔀 Tickers,
👥 Groups & stacking, 🎯 Run targets, 🛡 Risk & pauses and 📈 Per-market sizes;
a section or setting the mode does not use is not shown. You can switch
markets on or off and add new ones; set each market's size, max order and
leverage; and change run targets, groups, risk limits, the delta-neutral taking
settings, auto-spread's size and leverage, and the pause on big moves. Tap a setting, then send the new value as a
message, for example `3`, `250k` or `300-600`. The whole file is checked the way
the bot checks it at startup before anything is saved, so a value it would refuse
leaves the file unchanged. The `telegram:` block, the keys and the exchange
addresses cannot be changed from the chat.

**Rebalancing during a run** (`rebalance_usd`, or ⚙️ Settings → 👥 Groups & stacking →
Rebalance at $ apart). A hedged pair earns on one account what it loses on the
other, so the money drifts to one side, while sizes and stacking are held to the
smaller account. With `rebalance_usd: 300`, once a group has finished and two
accounts under one master are more than $300 apart, open result included, the bot
moves margin to level them, and says so in Telegram. It waits until none of that
master's groups is opening or closing (one that is holding is no obstacle), sends
only what the exchange lets the account transfer, and checks at most once a minute.
A transfer that got no answer is never repeated blindly: the balances are read
again first. Margin cannot move between masters. `0`, the default, is off; between
runs, 💰 Margin → ⚖️ Balance margin does the same by hand. It does not help in the
middle of a long hold when no group finishes.

**📅 Weekly report** covers one AURA week, Saturday 13:00 UTC to Saturday 13:00 UTC.
It shows the total balance of every account at both ends of the week, money that
came in from other wallets, what was spent (fees, spread/slippage and funding),
volume and its cost in bps, and the week's AURA for each master. The exchange keeps
no balance history, so the balances are worked back from today's: the bot takes
every trade, fee, funding payment and transfer since then and subtracts them.
What a position held with no hedge on any of these accounts made or lost on price
is a bet, not a cost: it is on a line of its own, `Trading PnL`, and not in Spent, the
bps or the cost per AURA. A hedge held on an account the bot does not know cannot
be seen, so its other half counts as Trading PnL.
The button opens the last finished week, with buttons for the last eight weeks
by their dates (`◀️ Earlier` goes further back, `/week 5` opens week 5).
Another week can be asked for while one is still being put together.
**📊 Avg cost, all weeks** (or `/week all`; in the terminal menu, `a`) adds up
every week since week 1 from one read of the history: total spent, volume and
its cost in bps and per $1M, AURA and the cost per AURA, the average of the weeks
that traded or earned, and a line per such week. It reads everything since
September, so it takes a few minutes.
**🔔 Every Saturday** sends the report on its own, about 30 minutes after the
payout.
**💸 Cost, this week**, under every 📊 Status answer, is the same report for the
week in progress, up to now: every run of the week, where the status's own cost
line counts the current run only.

The exchange returns only each account's latest few thousand trades, and says
nothing when it stops. An account that trades a lot loses its older trades within
days. The report notices this from the account's lifetime fees, and then counts
the week from the account's closed positions, which are far fewer and go back
further. They are used for as far back as none is missing, so a very busy account
can lose an older week there as well. So while the Telegram control is running, on or off a run, the bot saves each
account's lifetime totals (fees, realized and open result, funding), which the
exchange does keep, as they were at each week's end, in `week_totals.json` beside
the state file. A week whose trades are gone is then the difference between two of
those. Its volume is saved with them, worked out from the fee rate where trades
were already missing (shown with a `~`). An account
opened inside the week needs no saved totals. Without either, the report says
`not known`, or `at least` when part of the week can still be read. The all-weeks
total still includes such weeks when it is known when each account was opened;
their own lines show `?`.

---

## If it will not start

**"Not installed yet"** — run `install.bat` first.

**"This needs 64-bit Python 3.12 or newer"** — install a newer Python, delete
`app\.venv`, run `install.bat` again.

**"no BULK account exists"** — that master has no account on BULK yet. Deposit
USDC on BULK to create one.

**"master ... has no sub-account"** — every key in `private_key.local` needs at
least one. Create it from **Accounts Management → Create New Subaccount**.

**"access denied"** — this build is limited to accounts that signed up through
its owner's referral link, **<https://app.bulk.trade/ref/MAKER>** (no code to
type: the link carries the referral), or an invite from the owner. The account
checked is the master of the first key in `private_key.local`.

**"is not saved as UTF-8"** — `settings.yaml` was saved in the Windows code page.
Open it in Notepad, **Save As**, Encoding **UTF-8**.

---

## Files

| | |
|---|---|
| `ГАЙД_ПЕРЕД_ПЕРВЫМ_ЗАПУСКОМ.md` | start here: every step, in Russian |
| `install.bat` | one-time setup |
| `update.bat` | fetch the latest version; leaves your settings and keys alone |
| `run.bat` | start the bot |
| `install.sh`, `update.sh`, `run.sh` | the same three on Linux (Ubuntu 24.04) and macOS |
| `Mac - Install or Update.command` | macOS, double-click: install, and every update after |
| `Mac - Start.command` | macOS, double-click: start the bot, keeping the Mac awake |
| `service.sh` | Linux: keep Telegram control running across reboots (systemd) |
| `settings.yaml` | everything you can change |
| `private_key.local` | your master key(s), one per line |
| `proxy.local` | optional proxy, if BULK is blocked where you are |
| `logs.txt` | everything the bot has done; appears on the first run |
| `app/dev/release.bat` | build a zip to hand out, from a fresh clone rather than the folder |
| `app/vendor/` | the BULK library, so the install does not depend on GitHub |
| `app/docs/DESIGN.md` | how it works internally |

Everything else lives in `app/`, which you can ignore: the code, the test suite,
the tool settings, the longer guides, the local Python environment, and
`app/state/`, where the bot records what it has open — do not delete anything in
`app/state/` while a cycle is running.

<!-- новая версия -->
<!-- релиз 2 -->
<!-- reliz 3 -->
<!-- reliz 4 -->
