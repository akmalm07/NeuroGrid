import NeuroGrid.Model

namespace NeuroGrid

variable {Nonce Digest Blind : Type}

structure Commitments (Nonce Digest Blind : Type) where
  prompt : Nonce → Token → Blind → Digest
  state : Nonce → State → Blind → Digest

structure Request (Nonce Digest : Type) where
  nonce : Nonce
  prompt : Digest

structure Receipt (Digest : Type) where
  first : Token
  second : Token
  boundary : Digest

structure FirstOpening (Blind : Type) where
  prompt : Token
  promptBlind : Blind
  state : State
  stateBlind : Blind

structure SecondOpening (Blind : Type) where
  state : State
  stateBlind : Blind

def FirstRelation (c : Commitments Nonce Digest Blind) (q : Request Nonce Digest)
    (r : Receipt Digest) (w : FirstOpening Blind) : Prop :=
  c.prompt q.nonce w.prompt w.promptBlind = q.prompt ∧
    position w.prompt none = (r.first, w.state) ∧
    c.state q.nonce w.state w.stateBlind = r.boundary

def SecondRelation (c : Commitments Nonce Digest Blind) (q : Request Nonce Digest)
    (r : Receipt Digest) (w : SecondOpening Blind) : Prop :=
  c.state q.nonce w.state w.stateBlind = r.boundary ∧
    (position r.first (some w.state)).1 = r.second

def WholeRelation (c : Commitments Nonce Digest Blind) (q : Request Nonce Digest)
    (first second : Token) (token : Token) (blind : Blind) : Prop :=
  c.prompt q.nonce token blind = q.prompt ∧ reply token = (first, second)

theorem honestOpenings (c : Commitments Nonce Digest Blind)
    (nonce : Nonce) (prompt : Token) (promptBlind stateBlind : Blind) :
    ∃ q : Request Nonce Digest, ∃ r : Receipt Digest,
      q.nonce = nonce ∧ q.prompt = c.prompt nonce prompt promptBlind ∧
      (r.first, r.second) = reply prompt ∧
      FirstRelation c q r ⟨prompt, promptBlind, (position prompt none).2, stateBlind⟩ ∧
      SecondRelation c q r ⟨(position prompt none).2, stateBlind⟩ := by
  generalize step : position prompt none = prefill
  rcases prefill with ⟨first, state⟩
  let q : Request Nonce Digest := ⟨nonce, c.prompt nonce prompt promptBlind⟩
  let r : Receipt Digest :=
    ⟨first, (position first (some state)).1, c.state nonce state stateBlind⟩
  refine ⟨q, r, ?_, ?_, ?_, ?_, ?_⟩
  · rfl
  · rfl
  · simpa only [reply, step, r]
  · exact ⟨rfl, step, rfl⟩
  · exact ⟨rfl, rfl⟩

/-- Binding is required only for the two openings obtained in this execution. -/
theorem compose (c : Commitments Nonce Digest Blind) (q : Request Nonce Digest)
    (r : Receipt Digest) (a : FirstOpening Blind) (b : SecondOpening Blind)
    (ha : FirstRelation c q r a) (hb : SecondRelation c q r b)
    (bind : c.state q.nonce a.state a.stateBlind = c.state q.nonce b.state b.stateBlind →
      a.state = b.state) :
    a.state = b.state ∧ WholeRelation c q r.first r.second a.prompt a.promptBlind := by
  rcases ha with ⟨hp, hstep, hout⟩
  rcases hb with ⟨hin, hreply⟩
  have same := bind (hout.trans hin.symm)
  refine ⟨same, hp, ?_⟩
  unfold reply
  rw [hstep]
  change (r.first, (position r.first (some a.state)).1) = (r.first, r.second)
  rw [same, hreply]

/-- The accepted proof interface supplies local witnesses on the good event.
    Cryptographic extraction and binding are parameters, not Lean axioms. -/
theorem acceptedReply {Proof₀ Proof₁ : Type}
    (c : Commitments Nonce Digest Blind) (q : Request Nonce Digest) (r : Receipt Digest)
    (accept₀ : Request Nonce Digest → Token → Digest → Proof₀ → Prop)
    (accept₁ : Request Nonce Digest → Token → Token → Digest → Proof₁ → Prop)
    (p₀ : Proof₀) (p₁ : Proof₁)
    (extract₀ : accept₀ q r.first r.boundary p₀ → ∃ a, FirstRelation c q r a)
    (extract₁ : accept₁ q r.first r.second r.boundary p₁ → ∃ b, SecondRelation c q r b)
    (goodBinding : ∀ a b, FirstRelation c q r a → SecondRelation c q r b →
      c.state q.nonce a.state a.stateBlind = c.state q.nonce b.state b.stateBlind →
      a.state = b.state)
    (ok₀ : accept₀ q r.first r.boundary p₀) (ok₁ : accept₁ q r.first r.second r.boundary p₁) :
    ∃ t z, WholeRelation c q r.first r.second t z := by
  obtain ⟨a, ha⟩ := extract₀ ok₀
  obtain ⟨b, hb⟩ := extract₁ ok₁
  exact ⟨a.prompt, a.promptBlind, (compose c q r a b ha hb (goodBinding a b ha hb)).2⟩

theorem opensIssuedPrompt (c : Commitments Nonce Digest Blind) (q : Request Nonce Digest)
    (issued actual first second : Token) (issuedBlind actualBlind : Blind)
    (known : c.prompt q.nonce issued issuedBlind = q.prompt)
    (ok : WholeRelation c q first second actual actualBlind)
    (bind : c.prompt q.nonce issued issuedBlind = c.prompt q.nonce actual actualBlind →
      issued = actual) : reply issued = (first, second) := by
  rw [bind (known.trans ok.1.symm)]
  exact ok.2

theorem acceptedWhole {Proof : Type} (c : Commitments Nonce Digest Blind)
    (q : Request Nonce Digest) (issued first second : Token) (issuedBlind : Blind)
    (accept : Request Nonce Digest → Token → Token → Proof → Prop) (proof : Proof)
    (known : c.prompt q.nonce issued issuedBlind = q.prompt)
    (extraction : accept q first second proof → ∃ t z, WholeRelation c q first second t z)
    (bind : ∀ t z, c.prompt q.nonce issued issuedBlind = c.prompt q.nonce t z → issued = t)
    (ok : accept q first second proof) : reply issued = (first, second) := by
  obtain ⟨t, z, relation⟩ := extraction ok
  exact opensIssuedPrompt c q issued t first second issuedBlind z known relation (bind t z)

theorem splitOpensIssuedPrompt (c : Commitments Nonce Digest Blind)
    (q : Request Nonce Digest) (r : Receipt Digest) (issued : Token) (issuedBlind : Blind)
    (known : c.prompt q.nonce issued issuedBlind = q.prompt)
    (verified : ∃ t z, WholeRelation c q r.first r.second t z)
    (bind : ∀ t z, c.prompt q.nonce issued issuedBlind = c.prompt q.nonce t z → issued = t) :
    reply issued = (r.first, r.second) := by
  obtain ⟨t, z, relation⟩ := verified
  exact opensIssuedPrompt c q issued t r.first r.second issuedBlind z known relation (bind t z)

/-- Extracted local relations in the verifier's prescribed order. -/
inductive Run {S : Type} : List (S → S) → S → S → Prop where
  | empty (s : S) : Run [] s s
  | step (f : S → S) {fs : List (S → S)} {s middle last : S}
      (localStep : f s = middle) (rest : Run fs middle last) : Run (f :: fs) s last

/-- Once all adjacent openings are linked, the output is the ordered reference fold. -/
theorem runIsFold {S : Type} (layers : List (S → S)) (initial final : S)
    (run : Run layers initial final) : layers.foldl (fun s f => f s) initial = final := by
  induction run with
  | empty => rfl
  | step f localStep rest ih =>
    rw [List.foldl_cons, localStep]
    exact ih

/-- The invariant a growing-cache variant must authenticate at each transition. -/
theorem appendPreservesPrefix {A : Type} (prior : List A) (next : A) :
    (prior ++ [next]).take prior.length = prior ∧
    (prior ++ [next]).length = prior.length + 1 := by
  constructor
  · induction prior with
    | nil => rfl
    | cons head tail ih => simp [ih]
  · simp

end NeuroGrid
