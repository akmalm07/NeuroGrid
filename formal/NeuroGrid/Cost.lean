import Mathlib.Data.Nat.Basic
import Mathlib.Data.Finset.Card
import Lean.Elab.Tactic.Omega

namespace NeuroGrid

/-- Total operation count of the explicitly dimensioned dense decoder model. -/
def denseProjectionWork (layers width kv mlp positions vocab outputs : Nat) : Nat :=
  positions * layers * (2*width*width + 2*width*kv + 3*width*mlp) +
    outputs * width * vocab

theorem graniteDenseProjectionCounts :
    denseProjectionWork 1 4096 1024 12800 1 100352 0 = 199229440 ∧
    denseProjectionWork 0 4096 1024 12800 0 100352 1 = 411041792 ∧
    denseProjectionWork 1 4096 1024 6400 1 100352 0 + 78643200 = 199229440 := by
  decide

def flatProofBytes (jobs segmentBytes boundaryBytes header : Nat) : Nat :=
  header + jobs * segmentBytes + (jobs - 1) * boundaryBytes

theorem flatPayloadLowerBound (jobs segmentBytes boundaryBytes header : Nat) :
    jobs * segmentBytes ≤ flatProofBytes jobs segmentBytes boundaryBytes header := by
  unfold flatProofBytes
  omega

/-- Identical workers of capacity one collectively execute at most p*T work. -/
theorem workerCapacity (loads : List Nat) (elapsed : Nat)
    (fits : ∀ n ∈ loads, n ≤ elapsed) : loads.sum ≤ loads.length * elapsed := by
  induction loads with
  | nil => simp
  | cons n rest ih =>
    have hn := fits n (by simp)
    have hrest := ih (fun i hi => fits i (by simp [hi]))
    simp only [List.sum_cons, List.length_cons, Nat.succ_mul]
    omega

def mergeCount : Nat → Nat
  | 0 => 0
  | depth + 1 => 2 * mergeCount depth + 1

/-- A perfect binary aggregation tree has a logarithmic span and linear merge work. -/
theorem mergeCountExact (depth : Nat) : mergeCount depth + 1 = 2 ^ depth := by
  induction depth with
  | zero => rfl
  | succ depth ih =>
    rw [mergeCount, Nat.pow_succ, ← ih]
    omega

/-- Finite union bound for both extraction failures and both bindings. -/
theorem badEventCount {Trials : Type} [DecidableEq Trials]
    (extract₀ extract₁ stateBind promptBind : Finset Trials) :
    (((extract₀ ∪ extract₁) ∪ stateBind) ∪ promptBind).card ≤
      extract₀.card + extract₁.card + stateBind.card + promptBind.card := by
  have h₀ := Finset.card_union_le extract₀ extract₁
  have h₁ := Finset.card_union_le (extract₀ ∪ extract₁) stateBind
  have h₂ := Finset.card_union_le ((extract₀ ∪ extract₁) ∪ stateBind) promptBind
  omega

end NeuroGrid
