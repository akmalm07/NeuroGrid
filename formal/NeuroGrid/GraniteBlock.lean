import NeuroGrid.Arithmetic
import NeuroGrid.Protocol

namespace NeuroGrid.GraniteBlock

/-- The checked bounds on the three unsigned lanes of the Go lookup gadget. -/
structure RoundingRow where
  magnitude : Nat
  quotient : Nat
  remainder : Nat
  magnitudeFits : magnitude < 2 ^ 52
  quotientFits : quotient < 2 ^ 35
  remainderFits : remainder < 2 ^ 18

/-- Normal form of the generated affine remainder constraint. -/
def RoundingEquation (row : RoundingRow) : Prop :=
  ((row.magnitude + 131072 : Nat) : ZMod scalarModulus) =
  ((row.quotient * 262144 + row.remainder : Nat) : ZMod scalarModulus)

/-- The R1CS row extracted by TestGeneratedProjectionEquation, with wire order
    (constant one, magnitude, quotient, remainder). -/
def emittedRoundingEquation (m q r : ZMod scalarModulus) : Prop :=
  (131072 + m - 262144 * q) * 1 = r

theorem emittedRoundingCorresponds (row : RoundingRow) :
    emittedRoundingEquation row.magnitude row.quotient row.remainder ↔ RoundingEquation row := by
  unfold emittedRoundingEquation RoundingEquation
  rw [mul_one, sub_eq_iff_eq_add]
  simp [Nat.cast_add, Nat.cast_mul, add_comm, mul_comm]

theorem liftRoundingEquation (row : RoundingRow) (relation : RoundingEquation row) :
    row.magnitude + 131072 = row.quotient * 262144 + row.remainder := by
  have leftSmall : row.magnitude + 131072 < scalarModulus := by
    have hm := row.magnitudeFits
    norm_num [scalarModulus] at hm ⊢
    omega
  have rightSmall : row.quotient * 262144 + row.remainder < scalarModulus := by
    have hq := row.quotientFits
    have hr := row.remainderFits
    norm_num [scalarModulus] at hq hr ⊢
    omega
  exact boundedFieldInjective leftSmall rightSmall relation

def signedMagnitude (negative : Bool) (m : Nat) : Int :=
  if negative then -(m : Int) else m

theorem signedLookupRounding (row : RoundingRow) (negative : Bool)
    (relation : RoundingEquation row) :
    signedMagnitude negative row.quotient = roundQ18 (signedMagnitude negative row.magnitude) := by
  have hq := q18QuotientUnique _ _ _ (liftRoundingEquation row relation) row.remainderFits
  cases negative
  · have h : ¬(row.magnitude : Int) < 0 := by omega
    simp [signedMagnitude, roundQ18, hq, h]
  · by_cases zero : row.magnitude = 0
    · simp [signedMagnitude, roundQ18, hq, zero, roundMagnitudeQ18]
    · have pos : 0 < row.magnitude := Nat.pos_of_ne_zero zero
      simp [signedMagnitude, roundQ18, hq, pos]

/-- A checked nonzero radix digit decodes back to the strict original signed range. -/
theorem signedOffsetRange (digit bound : Int) (pos : 0 < digit) (fits : digit < 2 * bound) :
    -bound < digit - bound ∧ digit - bound < bound := by omega

theorem privatePackFitsField (width : Nat) (packing : width ≤ 252) :
    (2 : Nat) ^ width < scalarModulus := by
  exact lt_of_le_of_lt (Nat.pow_le_pow_right (by decide) packing) (by norm_num [scalarModulus])

/-- The cache codec and attention circuit both store a head, token, lane order. -/
def cacheIndex (length head token lane : Nat) : Nat :=
  (head * length + token) * 128 + lane

theorem cacheIndexFits (length head token lane : Nat)
    (headFits : head < 8) (tokenFits : token < length) (laneFits : lane < 128) :
    cacheIndex length head token lane < 8 * length * 128 := by
  have bound := Nat.mul_le_mul_right length (show head + 1 ≤ 8 by omega)
  rw [Nat.add_mul, Nat.one_mul] at bound
  unfold cacheIndex
  omega

/-- Appending in head-major storage moves old heads' bases but preserves every lane. -/
theorem cacheAppendPreservesLane {Value : Type} (before after : Nat → Value) (length : Nat)
    (copyConstraint : ∀ h t i : Nat, h < 8 → t < length → i < 128 →
      after (cacheIndex (length + 1) h t i) = before (cacheIndex length h t i))
    {head token lane : Nat} (h : head < 8) (t : token < length) (i : lane < 128) :
    cacheIndex (length + 1) head token lane < 8 * (length + 1) * 128 ∧
      after (cacheIndex (length + 1) head token lane) = before (cacheIndex length head token lane) := by
  exact ⟨cacheIndexFits _ _ _ _ h (by omega) i, copyConstraint head token lane h t i⟩

/-- An ordered set of independently opened chunks represents the same tensor at a handoff. -/
theorem linkedChunks {Lane Blind Digest : Type}
    (commit : List Lane → Blind → Digest) (first second : List (List Lane × Blind))
    (same : first.map (fun x => commit x.1 x.2) = second.map (fun x => commit x.1 x.2))
    (bind : ∀ a b : List Lane × Blind, commit a.1 a.2 = commit b.1 b.2 → a.1 = b.1) :
    first.map Prod.fst = second.map Prod.fst := by
  induction first generalizing second with
  | nil =>
    cases second with
    | nil => rfl
    | cons => simp at same
  | cons a tail ih =>
    cases second with
    | nil => simp at same
    | cons b rest =>
      have both := List.cons.inj same
      simp only [List.map_cons, bind a b both.1, ih rest both.2]

end NeuroGrid.GraniteBlock
