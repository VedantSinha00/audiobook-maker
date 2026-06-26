# How It Works — and What It Teaches

> A study document for **Audiobook Maker**, written for myself.
>
> This is not a code reference. It's a **learning doc about systems thinking**,
> using one real app as the worked example. The app happens to turn EPUBs into
> audiobooks; what makes it *interesting* is that it's a small, honest version of
> a problem you meet everywhere: **keeping something responsive while it does
> heavy work on a scarce, shared resource.**
>
> Every hard problem below ends with a 🧭 **portable principle** — a crisp rule,
> plus an honest note on where it applies and where it might not. The payoff is
> the last section: a toolkit of mental models I want to carry into the next
> thing I build.

---

## 0. The one idea to hold onto

If you remember nothing else, remember the shape of the problem:

> **A GUI that must stay responsive, doing slow CPU-bound work, on a single
> expensive shared resource (a 325 MB neural model), that can't be interrupted
> mid-call.**

Almost every non-obvious decision in this app — threads, chunking, pause, the
job gate, the model unload, even some of the bugs — is a direct consequence of
that one sentence. Architecture is rarely arbitrary. It's usually the *answer*
to a tension. Find the tension and the design stops looking like a pile of
features and starts looking like a series of forced moves.

🧭 **Principle — Find the core tension first.**
The whole architecture is an answer to it. When a codebase feels like
"why is this so complicated?", you usually haven't found the tension yet.
*Caveat:* some complexity really is accidental. The skill is telling forced
moves apart from cruft — and the test is "does this complexity trace back to a
real constraint?"

---

## 1. The big picture

The job, end to end:

```mermaid
flowchart LR
    A[EPUB file] -->|ebooklib + BeautifulSoup| B[chapters & text]
    B -->|optional normalization| C[clean text]
    C -->|Kokoro model, on CPU| D[audio chunks]
    D -->|concatenate| E[per-chapter audio]
    E -->|ffmpeg| F["MP3 / WAV / FLAC / OPUS<br/>or assembled M4B"]
```

That pipeline is the *easy* part — it's a straight line. The hard part is that
step "Kokoro model, on CPU" is **slow**, there's only **one** model, and the
user is staring at a window the whole time expecting it to stay alive.

So the real architecture isn't the pipeline. It's the machinery *around* the
pipeline that keeps it responsive and controllable:

```mermaid
flowchart TD
    UI["GUI thread<br/>(buttons, log, status)"]
    UI -->|"Convert clicked"| DISP["dispatcher thread"]
    DISP -->|"submits chapters"| POOL["worker pool<br/>(up to 4 threads)"]
    POOL --> ENG["ONE shared model<br/>(loaded once)"]
    ENG --> FF["ffmpeg<br/>(per chapter / M4B)"]
    POOL -->|"messages"| Q["thread-safe queue"]
    Q -->|"polled ~10x/sec"| UI
```

Notice the **queue** in the bottom. Workers never touch the UI directly. They
drop messages ("chapter 3 done", "generating chunk 5/12") into a queue, and the
GUI thread drains it on a timer. That one rule — *workers talk to the UI only
through a queue* — is what keeps the whole thing from corrupting itself. More on
why in the next section.

---

## 2. Why threads at all — and the model that makes them safe

### The rule that drives everything

A GUI framework has a single thread that owns the window: it processes clicks,
redraws, and runs your callbacks. If you do something slow *in that thread* —
like synthesize 20 minutes of audio — the window freezes. No redraws, no
clicks, the dreaded "Not Responding."

🧭 **Principle — Never block the thread the user is watching.**
Anything slow goes onto a different thread. The watched thread's only job is to
stay free to react. *Caveat:* "slow" is relative to human perception — roughly
anything over ~100ms. A fast function doesn't need a thread; threading has its
own costs (complexity, races), so you pay it only when responsiveness demands.

### The separation

So the app splits into two worlds:

- **The GUI thread** — owns every widget. Reads the dropdowns, updates the log,
  moves the progress bar. Fast and always available.
- **Worker threads** — do the heavy synthesis. Up to 4 of them, one per chapter
  in flight. They never, ever touch a widget.

```mermaid
sequenceDiagram
    participant U as User
    participant G as GUI thread
    participant D as Dispatcher
    participant W as Worker
    participant Q as Queue
    U->>G: clicks "Convert"
    G->>D: spawn dispatcher (returns instantly)
    Note over G: GUI thread is free again<br/>window stays responsive
    D->>W: submit chapter to pool
    W->>W: synthesize (slow!)
    W->>Q: "chapter done" message
    G->>Q: poll every ~100ms
    Q-->>G: drain messages
    G->>U: update log / progress
```

### Why the queue, specifically

You cannot safely update a widget from a worker thread — GUI toolkits are not
thread-safe, and doing so causes random corruption or crashes. The queue is the
**airlock** between the two worlds. Workers put plain data in; the GUI thread
takes it out *on its own thread* and does the widget updates there.

🧭 **Principle — Cross a thread boundary with data, not with actions.**
Don't let thread A reach into thread B's stuff. Hand B a message and let B act
on it, in B's own time, on B's own thread. *Where this recurs:* message queues
between services, Redux actions, actor models, `postMessage` between browser
workers. *Caveat:* the airlock adds latency and indirection; for truly trivial,
provably-safe shared state it can be overkill — but the bar for "provably safe"
under concurrency is higher than people think (see §4).

---

## 3. The heart: parallel work on one shared, slow, non-interruptible resource

This is the part worth really understanding. Everything so far was setup.

### 3a. One model, loaded once

The Kokoro model is ~325 MB on disk and takes ~1–2 seconds to load into memory.
The naive design (which this app *used* to have, in an earlier life) launched a
fresh subprocess per chapter — which **reloaded the entire model every time.**
16 chapters = 16 reloads = wasted minutes and gigabytes of churn.

The fix is almost embarrassingly simple to state: **load it once, share it.**
A single model instance lives in memory; all worker threads call into it.

But "share it" immediately raises the question that defines this whole section:
*what happens when 4 threads call the same shared thing at once?* For this
model, the inference call itself is thread-safe (the library was built for it),
so concurrent calls are fine. But that's a property you must *check*, not
assume — and §4 has a brutal story about a place where we assumed wrong.

```mermaid
flowchart TD
    W1[Worker 1] --> M((shared model))
    W2[Worker 2] --> M
    W3[Worker 3] --> M
    M -->|"loaded once,<br/>~325 MB"| RAM[(RAM)]
```

🧭 **Principle — Expensive shared resources want a single owner and a lifecycle.**
Don't create-and-destroy something costly per unit of work. Create it once, give
it a clear "who's allowed to load/unload it" story, and reuse it. *Where this
recurs:* database connection pools, GPU/CUDA contexts, file handles, HTTP client
sessions, thread pools themselves. *Caveat:* a single shared instance is a
coordination burden (locks, lifecycle, "is anyone using it?"). When work is
cheap and isolated, per-task creation is simpler and fine. The win shows up
precisely when creation is *expensive relative to the work.*

### 3b. The chunking insight — granularity is a design choice

Here's a subtle one that turned out to unlock three other features.

A whole chapter is too much text to synthesize in one model call, so the app
splits it into chunks and synthesizes them in a loop. The original chunk size
was ~1000 characters. Reasonable, right? Fewer calls, less overhead.

The problem: **a single model call cannot be interrupted.** Once you call
`create(chunk)`, you're committed until it returns. And a 1000-character chunk
takes **~20 seconds** on CPU.

Why does that matter? Because *the only moments the app can react* — to a pause,
to a job-count change, to a request to free memory — are **between chunks.** If a
chunk is 20 seconds long, then "pause" might mean "wait up to 20 seconds." That
felt broken, and it *was* broken, but not for the reason it looked like. It
wasn't a bug in pause. It was a **granularity** problem.

Cutting the chunk to ~250 characters (~4–5 seconds) made pause, job-throttling,
*and* memory-freeing all responsive at once — because all three are gated on
"reach the next between-chunk checkpoint," and we made the checkpoints closer
together.

```mermaid
flowchart LR
    subgraph big["1000-char chunks, ~20s each"]
      direction LR
      A1["chunk"] -->|"20s — can't react"| A2["checkpoint"]
    end
    subgraph small["250-char chunks, ~5s each"]
      direction LR
      B1["chunk"] -->|"5s"| B2["✓"] --> B3["chunk"] -->|"5s"| B4["✓"]
    end
```

🧭 **Principle — You can only interrupt work at the boundaries you build in.**
Granularity is not a performance detail; it's how *reactive* your system can be.
The size of your work unit is the floor on your response time. *Where this
recurs:* streaming a download in pieces so it's cancellable, breaking a long
loop so it can check a timeout, a game loop's frame budget, batch jobs that
checkpoint so they can resume. *Caveat:* smaller units cost more overhead (more
calls, more bookkeeping). The right granularity balances responsiveness against
that overhead — here, ~5s was the sweet spot; 50ms would've been wasteful.

### 3c. Pause that actually frees the CPU

The first version of "pause" only stopped *new chapters* from starting. But with
several chapters already in flight, they all ran to completion — so the CPU
stayed pinned. Pause didn't feel like pause.

The real fix uses 3b's checkpoints. Between every chunk, each worker checks: *am
I paused?* If so, it **blocks** there — sleeps, holding its place — until
resumed. Because the checkpoints are now ~5 seconds apart, hitting pause quiets
the whole machine within a few seconds, across all workers at once. Resume, and
each picks up from its next chunk. No work lost.

🧭 **Principle — Every long-running operation needs a cancellation/suspension
story, designed in from the start.**
"How does this stop?" is a first-class question, not an afterthought. And the
answer lives at the checkpoints you built in 3b. *Where this recurs:* cancellable
promises/tasks, `CancellationToken`, cooperative scheduling, a worker that polls
a "should I keep going?" flag. *Caveat:* cooperative cancellation (asking work to
stop at checkpoints) is gentle but not instant; forceful cancellation (killing a
thread/process) is instant but can corrupt state. We chose cooperative on
purpose — see 3d for why suspending beats killing.

### 3d. Adaptive parallelism — park, don't kill

The app lets you change "how many chapters at once" *during* a run. Lower it from
4 to 2 because you want your laptop back; the extra chapters should stop using
CPU **immediately.**

There were two ways to do this:

- **Kill** the excess chapters — discard their half-finished work, redo later.
- **Park** them — freeze them mid-chapter, holding their partial work, and resume
  when there's room again.

We park. Each in-flight chapter has a *rank* (the order it started). Between
chunks, a worker checks: *is my rank within the current limit?* If yes, it keeps
going. If the limit dropped below its rank, it **parks** — blocks until a slot
frees (an earlier chapter finishes) or the limit rises again. The first N
chapters by age keep running; the rest wait, holding their progress.

```mermaid
flowchart TD
    subgraph before["limit = 4 (all running)"]
      C1["ch1 ▶ running"]
      C2["ch2 ▶ running"]
      C3["ch3 ▶ running"]
      C4["ch4 ▶ running"]
    end
    subgraph after["lowered to 2 — park the youngest two"]
      D1["ch1 ▶ running"]
      D2["ch2 ▶ running"]
      D3["ch3 ⏸ parked"]
      D4["ch4 ⏸ parked"]
    end
    before -->|"user lowers job count"| after
```

The key insight: parked work isn't lost, it's *suspended*. The partial audio
sits in memory, the worker sleeps, the CPU is freed. Raise the limit and it
wakes exactly where it stopped.

🧭 **Principle — Prefer suspending reclaimable work to discarding it.**
If pausing is cheap and the work is expensive to redo, park it. Killing throws
away effort and often corrupts state; parking keeps both. *Where this recurs:*
OS process scheduling (the kernel parks your process, doesn't kill it, when
something else needs the CPU), backpressure in queues (slow the producer, don't
drop the data), connection pools handing out a fixed number of slots,
rate-limiters that delay rather than reject. *Caveat:* parked work still holds
resources (here, RAM for partial audio). If the thing you're short on is the
*same* resource the parked work is holding, parking doesn't help and you may need
to discard or spill to disk. Know which resource is actually scarce.

### 3e. Freeing the model from RAM — but only when nobody's using it

Last and trickiest. When the app is paused for a while, why keep 325 MB of model
in RAM doing nothing? So: after ~5 seconds of continuous pause, **unload the
model**, freeing the memory. On resume, reload it (~1–2s) and continue.

This sounds like a memory feature. It's actually a **coordination** problem,
and that reframe is the whole lesson.

You cannot just drop the model whenever you feel like it. If a worker is *inside*
a `create()` call when you yank the model out from under it — crash. So unloading
has a precondition: **no synthesis may be in flight.** The app tracks a counter
of "how many workers are currently inside a model call." Unload is only allowed
to proceed when that counter is **zero**:

```mermaid
flowchart TD
    P["paused ≥ 5s?"] -->|yes| Q{"any worker<br/>inside create()?"}
    Q -->|"yes (counter > 0)"| W["wait, retry shortly"]
    W --> Q
    Q -->|"no (counter == 0)"| U["unload model<br/>free ~325 MB → ~12 MB"]
    R["resume"] -->|"next chunk needs it"| L["reload (~1-2s)"]
```

And the resume side has its own coordination trap: when several parked workers
wake at once and all need the model, they'd each try to reload it — 4 reloads, a
4× memory spike, the exact opposite of the goal. The guard is a lock with a
double-check: the first waker reloads, the rest find it already there and reuse
it. **One reload, not N.**

🧭 **Principle — Safely reclaiming a shared resource is a coordination problem,
not a memory problem.**
"Free it" is easy; "free it without breaking whoever's using it, and reload it
exactly once" is the actual work. The hard part is always *knowing nobody's
mid-use* and *making sure only one party does the expensive re-acquire.* *Where
this recurs:* garbage collectors (can't collect what's still referenced), safe
shutdown / draining (finish in-flight requests before killing the server),
lock-before-free in manual memory management, lazy singletons under concurrency.
*Caveat:* this coordination adds latency (the unload waits; the reload costs
seconds). It's worth it when the resource is big and the idle periods are long —
exactly our case. For small or briefly-idle resources, just keep them.

---

## 4. The journey — bugs as recognition training

The best learning in this project came from things breaking. Each bug below is
framed the way that's actually useful later: not "what was the fix" but **"what
was the *smell* — the recognizable shape that, next time, makes me suspect this
class of bug before it bites."**

### Bug 1 — The cp1252 crash (text that couldn't be printed)

**Symptom:** conversions died with a `UnicodeEncodeError` about character maps.
**Reasoning:** the TTS subprocess printed fancy progress glyphs; Windows defaulted
its output encoding to legacy cp1252, which can't represent them, so the
*printing* crashed the worker — and that killed the synthesis with it.
**The smell:** *text crossing a boundary* (process, file, network) is where
encoding assumptions go to die. Anytime bytes leave your program, ask "whose
encoding?" The default is rarely UTF-8 on Windows.

### Bug 2 — "function() argument 'code' must be code, not str" (the import race)

**Symptom:** an inscrutable error, *intermittently*, when previewing or
converting.
**Reasoning:** the model library was being imported lazily — and sometimes that
first import happened on a *worker thread*. That import pulls in modules that
aren't safe to import from a non-main thread while the main thread is also
touching imports. Two threads, both fiddling with Python's import machinery,
collided.
**The smell:** *intermittent* + *only under concurrency* = a race. And the word
"sometimes" is the tell. The fix was to do the import once, eagerly, on the main
thread — so the dangerous step happens in a controlled place before any worker
runs.

### Bug 3 — `BadZipFile: Overlapped entries` (the shared file handle)

**Symptom:** parallel synthesis occasionally crashed reading a voice, claiming
the voices file was a "zip bomb."
**Reasoning:** the voices were stored as a lazy zip-backed file with **one shared
file handle**. Each worker read a voice by seeking and reading on that *same*
handle. Two threads seeking the same handle at once corrupt each other's reads.
This wasn't even our code — it was how the library loaded voices — but our
parallelism *exposed* it.
**The smell:** **shared mutable state + multiple threads = suspect it first.** A
file handle has a position (mutable); a zip reader seeks (mutates); sharing that
across threads is a classic data race. The fix was to copy each voice out *once*,
under a lock, into an immutable array — after which workers touch only their own
copies, never the shared handle.

### Bug 4 — The chunk-size discovery (the *systems* bug disguised as a *speed* bug)

**Symptom:** pause felt sluggish; freeing memory while paused "didn't work."
**Reasoning:** covered in 3b — a single chunk took ~20s and couldn't be
interrupted, so every reactive feature was up to 20s late. It *looked* like three
separate bugs (slow pause, broken unload, laggy job-change). It was **one**
property: the work unit was too coarse.
**The smell:** when several unrelated-seeming responsiveness problems share the
same magnitude of delay, suspect a **common granularity bottleneck**, not three
bugs. Look for the loop they all wait on.

🧭 **Meta-principle — Bugs cluster where two timelines meet.**
Concurrency, async, process boundaries, the seam between your code and a library:
that's where the subtle, intermittent, "works on my machine" bugs live. When
something is flaky, your first hypothesis should be "two things are happening at
once and stepping on each other," and your first suspect should be **shared
mutable state.** *Caveat:* not every bug is a race — plenty are plain logic
errors. But the *intermittent* ones, the *only-under-load* ones, almost always
are, and that's the cheap heuristic that saves hours.

---

## 5. The supporting cast (just enough)

These matter, but they're the straightforward parts — included so the concurrency
story has ground to stand on.

- **EPUB parsing.** `ebooklib` cracks open the EPUB (which is really a zip of
  HTML); `BeautifulSoup` pulls readable text out of each chapter's HTML, and the
  table of contents gives real chapter titles. Front-matter stubs (cover, TOC
  shells) get filtered out.
- **The TTS model (Kokoro).** A neural text-to-speech model run via ONNX Runtime
  on the CPU. You feed it text + a *voice* (a small numeric "fingerprint" array)
  and it returns audio samples.
- **Voice blending.** Because a voice is just an array, you can *average two of
  them* (weighted) to get a new in-between voice. `bf_isabella*0.6 + bf_emma*0.4`
  literally means "0.6 of Isabella's fingerprint plus 0.4 of Emma's." That a
  voice is *data you can do math on* is a quietly beautiful idea.
- **Audio assembly (ffmpeg).** The synthesized samples are encoded to MP3/WAV/etc.
  For M4B, ffmpeg stitches the per-chapter files into one audiobook with chapter
  markers, the cover image, and metadata. ffmpeg is the swiss-army knife you
  shell out to rather than reimplement.

🧭 **Principle — Don't reimplement the boring, solved, gnarly parts.**
Audio encoding and container formats are decades of edge cases. Shelling out to
ffmpeg is not a cop-out; it's leverage. *Caveat:* a dependency is a liability too
(it must be installed, versions drift). The trade is usually worth it for
genuinely hard, well-solved problems — less so for trivial things where the dep
costs more than the code it saves.

---

## 6. Decisions & tradeoffs (the judgment calls)

A quick ledger of the choices and what each one *cost*, because the cost is the
part that's easy to forget:

| Decision | Why | What it cost |
|---|---|---|
| **ONNX runtime, not PyTorch** | Already installed; no GPU here, so PyTorch's GPU edge is moot; ~2GB lighter | No per-token timestamps → subtitles are sentence-level, not word-level |
| **In-process model, not subprocess-per-chapter** | Load once, not 16×; huge speed/RAM win | Now I own the concurrency problem (this whole doc) instead of the OS owning it |
| **~250-char chunks, not ~1000** | Makes pause / throttle / unload responsive (3b) | Slightly more per-call overhead |
| **Park excess workers, not kill** | No work lost; instant CPU relief (3d) | Parked work still holds RAM |
| **Unload model on pause** | Free 325MB during long idle pauses | Coordination complexity + ~1–2s reload on resume |
| **Cooperative cancellation (checkpoints)** | Safe; no corrupted half-files | Not instant — bounded by chunk time |

🧭 **Principle — Every decision has a cost; write it down.**
A choice you can't name the downside of is a choice you don't fully understand.
The table above is more useful than any single "right answer" because it shows the
*shape of the trade.* *Caveat:* don't over-analyze cheap, reversible decisions —
spend the rigor on the ones that are expensive to undo.

---

## 7. The toolkit I keep — portable mental models

Strip away the audiobooks. Here's what this project actually taught, in a form I
can reuse on the next thing:

1. **Find the core tension first.** The architecture is its answer. (§0)
2. **Never block the thread the user is watching.** Responsiveness is a threading
   decision. (§2)
3. **Cross thread boundaries with data, not actions.** Hand off messages; don't
   reach across. (§2)
4. **Expensive shared resources want a single owner and a lifecycle.** Create
   once, coordinate access. (§3a)
5. **Granularity is a design choice.** Your work-unit size is the floor on your
   response time — and on how interruptible you can be. (§3b)
6. **Every long operation needs a cancellation story, designed in.** And it lives
   at the checkpoints you built. (§3c)
7. **Suspend reclaimable work; don't discard it.** Parking beats killing when
   pausing is cheaper than redoing. (§3d)
8. **Safely reclaiming a shared resource is coordination, not memory.** The hard
   part is "is anyone using it?" and "who re-acquires it?" (§3e)
9. **Bugs cluster where two timelines meet — suspect shared mutable state first.**
   Intermittent + under-load = race. (§4)
10. **Name every decision's cost.** Understanding = knowing the downside. (§6)

### How to take this further

These ideas have names and whole bodies of study behind them. If I want to deepen
the systems thinking this project started:

- **Concurrency & synchronization** — locks, condition variables, the producer/
  consumer pattern (which is *exactly* our queue), and why "shared mutable state"
  is the root of most of it. (Then: lock-free structures, actor models.)
- **Backpressure & flow control** — what "park, don't kill" generalizes to.
  Reactive streams, bounded queues, TCP's own flow control. The question "what
  happens when the producer outruns the consumer?" is everywhere.
- **Resource lifecycle management** — pools (connections, threads), acquire/
  release discipline, RAII / context managers, safe shutdown and draining. The
  §3e problem in its general form.
- **Scheduling** — how operating systems decide who runs when. Our "park the
  youngest, resume on a free slot" is a tiny scheduler. Reading how *real* ones
  work (preemption, priorities, fairness) reframes a lot.
- **The general skill: spotting the scarce resource.** In almost any system worth
  reasoning about, there's *one* thing that's the bottleneck — CPU, memory, a
  connection limit, an API rate cap, a single-threaded service. Find it, and the
  design problem usually collapses into "how do I share this one scarce thing
  fairly and safely?" That question — more than any specific technique — is the
  thing I want to get fast at recognizing.

---

*This document pairs with `DEV_NOTES.md` (the build-history tracker) and the
`README.md` (setup & usage). Those are the "what"; this is the "why."*
