import Mathlib.Data.ZMod.Basic
import Mathlib.Tactic.NormNum

namespace NeuroGrid

/-- The scalar modulus used by the BN254 prototype. -/
def scalarModulus : Nat :=
  21888242871839275222246405745257275088548364400416034343698204186575808495617

theorem boundedResidueInjective {p x y : Nat} (hx : x < p) (hy : y < p)
    (h : x % p = y % p) : x = y := by
  simpa only [Nat.mod_eq_of_lt hx, Nat.mod_eq_of_lt hy] using h

theorem boundedFieldInjective {p x y : Nat} (hx : x < p) (hy : y < p)
    (h : (x : ZMod p) = (y : ZMod p)) : x = y := by
  apply boundedResidueInjective hx hy
  simpa only [ZMod.val_natCast] using congrArg ZMod.val h

def roundMagnitudeQ18 (n : Nat) : Nat := (n + 131072) / 262144

def roundQ18 (n : Int) : Int :=
  if n < 0 then -(roundMagnitudeQ18 n.natAbs : Int)
  else (roundMagnitudeQ18 n.natAbs : Int)

theorem q18QuotientUnique (n q r : Nat)
    (h : n + 131072 = q * 262144 + r) (hr : r < 262144) :
    q = roundMagnitudeQ18 n := by
  unfold roundMagnitudeQ18
  omega

theorem q18Roundoff (n : Nat) :
    roundMagnitudeQ18 n * 262144 ≤ n + 131072 ∧
    n ≤ roundMagnitudeQ18 n * 262144 + 131072 := by
  unfold roundMagnitudeQ18
  omega

theorem q18PositiveTie (q : Nat) :
    roundMagnitudeQ18 (q * 262144 + 131072) = q + 1 := by
  unfold roundMagnitudeQ18
  omega

theorem q18NegativeTie (q : Nat) :
    roundQ18 (-(Int.ofNat (q * 262144 + 131072))) = -(Int.ofNat (q + 1)) := by
  have hpNat : 0 < q * 262144 + 131072 := by omega
  have hp : (0 : Int) < (↑(q * 262144 + 131072) : Int) := Int.ofNat_lt.mpr hpNat
  have h : -(Int.ofNat (q * 262144 + 131072)) < 0 := neg_lt_zero.mpr hp
  have ab : (Int.ofNat (q * 262144 + 131072)).natAbs = q * 262144 + 131072 := rfl
  rw [roundQ18, if_pos h, Int.natAbs_neg, ab, q18PositiveTie]
  rfl

/-- Per-lane arithmetic for the widened Granite projection policy. -/
theorem graniteProjectionMagnitude :
    (2 ^ 14 * (2 ^ 52 - 1) * (2 ^ 24 - 1) : Nat) < scalarModulus / 2 := by
  norm_num [scalarModulus]

/-- A radix 2^26 limb times a 24-bit weight, summed over 4096 lanes.
    The high limb of a negative value may equal -2^26. -/
theorem graniteLimbFitsSigned64 :
    (2 ^ 12 * 2 ^ 26 * (2 ^ 24 - 1) : Nat) < 2 ^ 63 := by
  norm_num

theorem graniteLimbRange (lane : Int)
    (lo : -4503599627370496 ≤ lane) (hi : lane < 4503599627370496) :
    0 ≤ lane % 67108864 ∧ lane % 67108864 < 67108864 ∧
    -67108864 ≤ lane / 67108864 ∧ lane / 67108864 < 67108864 := by omega

theorem exactLimbProduct (lane weight : Int) :
    lane * weight = (lane % 67108864) * weight + 67108864 * ((lane / 67108864) * weight) := by
  have split : lane = lane % 67108864 + 67108864 * (lane / 67108864) := by omega
  calc
    lane * weight = (lane % 67108864 + 67108864 * (lane / 67108864)) * weight :=
      congrArg (fun x => x * weight) split
    _ = _ := by rw [add_mul, mul_assoc]

theorem compareBit (x y : Nat) (hx : x < 16384) (hy : y < 16384) :
    let d := (16384 + (x : Int) - y)
    0 ≤ d ∧ d < 32768 ∧ (d < 16384 ↔ x < y) := by omega

theorem signedResidueInjective {p bound x y : Int}
    (hb : 2 * bound ≤ p) (hx₀ : -bound ≤ x) (hx₁ : x < bound)
    (hy₀ : -bound ≤ y) (hy₁ : y < bound) (h : x % p = y % p) : x = y := by
  have shifted : (x + bound) % p = (y + bound) % p := by
    rw [Int.add_emod x bound p, Int.add_emod y bound p, h]
  rw [Int.emod_eq_of_lt (by omega : 0 ≤ x + bound) (by omega : x + bound < p),
      Int.emod_eq_of_lt (by omega : 0 ≤ y + bound) (by omega : y + bound < p)] at shifted
  omega

def packedLanes : List Nat → Nat
  | [] => 0
  | head :: rest => head + 32 * packedLanes rest

theorem packedLanesBound (lanes : List Nat) (valid : ∀ n ∈ lanes, n < 32) :
    packedLanes lanes < 32 ^ lanes.length := by
  induction lanes with
  | nil => decide
  | cons a rest ih =>
    have ha : a < 32 := valid a (by simp)
    have hr := ih (fun i hi => valid i (by simp [hi]))
    simp only [packedLanes, List.length_cons, Nat.pow_succ]
    rw [Nat.mul_comm (32 ^ rest.length) 32]
    omega

theorem packedLanesInjective (x y : List Nat) (sameLength : x.length = y.length)
    (hx : ∀ n ∈ x, n < 32) (hy : ∀ n ∈ y, n < 32)
    (eq : packedLanes x = packedLanes y) : x = y := by
  induction x generalizing y with
  | nil => exact (List.length_eq_zero_iff.mp sameLength.symm).symm
  | cons a rest ih =>
    cases y with
    | nil => simp at sameLength
    | cons b tail =>
      have ha : a < 32 := hx a (by simp)
      have hb : b < 32 := hy b (by simp)
      have headEquality : a = b := by
        have h := congrArg (fun n => n % 32) eq
        simpa [packedLanes, Nat.add_mod, Nat.mul_mod, Nat.mod_eq_of_lt ha, Nat.mod_eq_of_lt hb] using h
      have tailEquality : packedLanes rest = packedLanes tail := by
        simp only [packedLanes] at eq
        omega
      rw [headEquality, ih tail (by simpa using sameLength)
        (fun n hn => hx n (by simp [hn])) (fun n hn => hy n (by simp [hn])) tailEquality]

end NeuroGrid
