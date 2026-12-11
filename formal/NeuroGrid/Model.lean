import NeuroGrid.Arithmetic

namespace NeuroGrid

abbrev Token := Fin 4
abbrev Vec := Nat × Nat

structure KV where
  key : Vec
  value : Vec
  deriving DecidableEq, Repr

abbrev State := KV × KV

def embed (t : Token) : Vec :=
  match t.val with
  | 0 => (1, 0)
  | 1 => (0, 1)
  | 2 => (2, 1)
  | _ => (1, 2)

def dot (a b : Vec) : Nat := a.1*b.1 + a.2*b.2

def block (second : Bool) (x : Vec) (previous : Option KV) : Vec × KV :=
  let (a, b) := x
  let q := if second then (a+b,b) else (2*a,b)
  let k := if second then (a,2*b) else (a,a+b)
  let v := if second then (a,a+b) else (a+b,b)
  let use := match previous with
    | none => v
    | some old => if dot q k < dot q old.key then old.value else v
  ((a+use.1,b+use.2), ⟨k,v⟩)

def logits (x : Vec) : Token → Nat :=
  fun t => match t.val with
    | 0 => 2*x.1
    | 1 => 2*x.2
    | 2 => x.1+x.2+1
    | _ => 3*x.2

def prefer (score : Token → Nat) (best next : Token) : Token :=
  if score best < score next then next else best

def greedy (x : Vec) : Token :=
  let score := logits x
  prefer score (prefer score (prefer score 0 1) 2) 3

theorem preferTie (score : Token → Nat) (a b : Token) (h : score a = score b) :
    prefer score a b = a := by simp [prefer, h]

theorem preferDominates (score : Token → Nat) (a b : Token) :
    score a ≤ score (prefer score a b) ∧ score b ≤ score (prefer score a b) := by
  unfold prefer
  split <;> omega

theorem greedyMax (x : Vec) (t : Token) : logits x t ≤ logits x (greedy x) := by
  let f := logits x
  let c := prefer f 0 1
  let d := prefer f c 2
  have h₀ := preferDominates f 0 1
  have h₁ := preferDominates f c 2
  have h₂ := preferDominates f d 3
  have cases : ∀ v : Token, v = 0 ∨ v = 1 ∨ v = 2 ∨ v = 3 := by decide
  change f t ≤ f (prefer f d 3)
  rcases cases t with e | e | e | e <;> rw [e]
  · exact h₀.1.trans (h₁.1.trans h₂.1)
  · exact h₀.2.trans (h₁.1.trans h₂.1)
  · exact h₁.2.trans h₂.1
  · exact h₂.2

def position (token : Token) (previous : Option State) : Token × State :=
  let (hidden, left) := block false (embed token) (previous.map Prod.fst)
  let (output, right) := block true hidden (previous.map Prod.snd)
  (greedy output, (left, right))

theorem layerComposition (token : Token) (past : Option State) (mid out : Vec) (left right : KV)
    (first : block false (embed token) (past.map Prod.fst) = (mid, left))
    (second : block true mid (past.map Prod.snd) = (out, right)) :
    position token past = (greedy out, (left, right)) := by
  unfold position
  rw [first]
  change (let (output, kv) := block true mid (past.map Prod.snd)
    (greedy output, (left, kv))) = (greedy out, (left, right))
  rw [second]

def reply (prompt : Token) : Token × Token :=
  let prefill := position prompt none
  (prefill.1, (position prefill.1 (some prefill.2)).1)

theorem replyExamples : reply 0 = (0, 0) ∧ reply 1 = (3, 3) ∧
    reply 2 = (3, 3) ∧ reply 3 = (3, 3) := by decide

theorem publicReplyCanIdentifyPrompt : ∀ t : Token, reply t = (0, 0) → t = 0 := by
  decide

def smallVec (x : Vec) := x.1 < 32 ∧ x.2 < 32

def smallKV (x : KV) := smallVec x.key ∧ smallVec x.value

def inRange (second : Bool) (x : Vec) (old : Option KV) : Prop :=
  let (a,b) := x
  let q := if second then (a+b,b) else (2*a,b)
  let (y, fresh) := block second x old
  smallVec x ∧ smallVec q ∧ smallVec y ∧ smallKV fresh ∧
    dot q fresh.key < 1024 ∧
    (match old with | none => True | some cache => dot q cache.key < 1024) ∧
    ∀ t, logits y t < 1024

instance inRangeDecidable (s : Bool) (x : Vec) (old : Option KV) :
    Decidable (inRange s x old) := by
  unfold inRange smallKV smallVec
  cases old <;> infer_instance

/-- Exhaust all four prompts and both decoded positions in the actual small model. -/
theorem smallArithmeticSafety (prompt : Token) :
    let x := embed prompt
    let (h, c₀) := block false x none
    let (y, c₁) := block true h none
    let x' := embed (greedy y)
    let (h', _) := block false x' (some c₀)
    inRange false x none ∧ inRange true h none ∧
      inRange false x' (some c₀) ∧ inRange true h' (some c₁) := by
  have all : ∀ t : Token,
      let x := embed t
      let (h, c₀) := block false x none
      let (y, c₁) := block true h none
      let x' := embed (greedy y)
      let (h', _) := block false x' (some c₀)
      inRange false x none ∧ inRange true h none ∧
        inRange false x' (some c₀) ∧ inRange true h' (some c₁) := by decide
  exact all prompt

theorem smallIntermediatesFitField : (1024 : Nat) < scalarModulus := by
  norm_num [scalarModulus]

/-- The first decode block can select an arbitrary value opened by a worker. -/
theorem admittedFirstResidual (input value : Vec)
    (inputA : input.1 ≤ 2) (inputB : input.2 ≤ 2)
    (valueA : value.1 ≤ 31) (valueB : value.2 ≤ 31) :
    input.1 + value.1 ≤ 33 ∧ input.2 + value.2 ≤ 33 := by omega

/-- Both current keys and arbitrary five-bit old keys fit this uniform bound. -/
theorem admittedAttentionScore (q k : Vec)
    (qa : q.1 ≤ 66) (qb : q.2 ≤ 33) (ka : k.1 ≤ 66) (kb : k.2 ≤ 66) :
    dot q k < 16384 := by
  have bound := Nat.add_le_add (Nat.mul_le_mul qa ka) (Nat.mul_le_mul qb kb)
  exact lt_of_le_of_lt bound (by decide)

theorem pilotPackedCacheFitsField : (32 ^ 8 : Nat) < scalarModulus := by
  norm_num [scalarModulus]

end NeuroGrid
