import Mathlib.Algebra.BigOperators.Ring.Finset
import Mathlib.Algebra.BigOperators.Group.Finset.Sigma

open scoped BigOperators

namespace NeuroGrid

/-- Contract the product's batch and output axes into one reduction-axis claim. -/
theorem contractedMatmul {R I J K : Type} [CommSemiring R] [Fintype I] [Fintype J] [Fintype K]
    (activation : I → K → R) (weight : K → J → R) (left : I → R) (right : J → R) :
    (∑ i, ∑ j, left i * (∑ k, activation i k * weight k j) * right j) =
      ∑ k, (∑ i, left i * activation i k) * (∑ j, weight k j * right j) := by
  have reorder (i : I) :
      (∑ j, left i * (∑ k, activation i k * weight k j) * right j) =
        ∑ k, ∑ j, (left i * activation i k) * (weight k j * right j) := by
    calc
      _ = ∑ j, ∑ k, (left i * activation i k) * (weight k j * right j) := by
        simp_rw [Finset.mul_sum, Finset.sum_mul, mul_assoc]
      _ = _ := Finset.sum_comm
  calc
    _ = ∑ i, ∑ k, ∑ j, (left i * activation i k) * (weight k j * right j) := by
      simp_rw [reorder]
    _ = ∑ k, ∑ i, ∑ j, (left i * activation i k) * (weight k j * right j) := Finset.sum_comm
    _ = _ := by simp_rw [Finset.sum_mul, Finset.mul_sum]

end NeuroGrid
