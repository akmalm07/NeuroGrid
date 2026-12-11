package privatepilot

import "github.com/consensys/gnark/frontend"

// The graph is shared by ordinary inference and the constraint builder.
type arithmetic[T any] interface {
	constant(int) T
	add(T, T) T
	mul(T, T) T
	equal(T, T) T
	less(T, T) T
	selectValue(T, T, T) T
}

type vector[T any] [2]T
type cache[T any] [4]T
type state[T any] [2]cache[T]

var embeddings = [4][2]int{{1, 0}, {0, 1}, {2, 1}, {1, 2}}

func embed[T any](op arithmetic[T], token T) vector[T] {
	result := vector[T]{op.constant(0), op.constant(0)}
	for i, row := range embeddings {
		selected := op.equal(token, op.constant(i))
		for j, weight := range row {
			result[j] = op.add(result[j], op.mul(selected, op.constant(weight)))
		}
	}
	return result
}

func dot[T any](op arithmetic[T], x, y vector[T]) T {
	return op.add(op.mul(x[0], y[0]), op.mul(x[1], y[1]))
}

func block[T any](op arithmetic[T], index int, x vector[T], old *cache[T]) (vector[T], cache[T]) {
	a, b := x[0], x[1]
	ab, two := op.add(a, b), op.constant(2)
	q, k, v := vector[T]{op.mul(two, a), b}, vector[T]{a, ab}, vector[T]{ab, b}
	if index == 1 {
		q, k, v = vector[T]{ab, b}, vector[T]{a, op.mul(two, b)}, vector[T]{a, ab}
	}
	value := v
	if old != nil {
		prior := op.less(dot(op, q, k), dot(op, q, vector[T]{old[0], old[1]}))
		value = vector[T]{op.selectValue(prior, old[2], v[0]), op.selectValue(prior, old[3], v[1])}
	}
	return vector[T]{op.add(a, value[0]), op.add(b, value[1])}, cache[T]{k[0], k[1], v[0], v[1]}
}

func greedy[T any](op arithmetic[T], x vector[T]) T {
	a, b := x[0], x[1]
	two := op.constant(2)
	logits := [4]T{op.mul(two, a), op.mul(two, b), op.add(op.add(a, b), op.constant(1)),
		op.mul(op.constant(3), b)}
	best, token := logits[0], op.constant(0)
	for i := 1; i < len(logits); i++ {
		better := op.less(best, logits[i])
		best = op.selectValue(better, logits[i], best)
		token = op.selectValue(better, op.constant(i), token)
	}
	return token
}

func position[T any](op arithmetic[T], token T, old *state[T]) (T, state[T]) {
	var fresh state[T]
	x := embed(op, token)
	for i := range fresh {
		var prior *cache[T]
		if old != nil {
			prior = &old[i]
		}
		x, fresh[i] = block(op, i, x, prior)
	}
	return greedy(op, x), fresh
}

type cpu struct{}

func (cpu) constant(x int) int { return x }
func (cpu) add(x, y int) int   { return x + y }
func (cpu) mul(x, y int) int   { return x * y }
func (cpu) equal(x, y int) int { return cpu{}.selectValueBool(x == y) }
func (cpu) less(x, y int) int  { return cpu{}.selectValueBool(x < y) }
func (cpu) selectValueBool(x bool) int {
	if x {
		return 1
	}
	return 0
}
func (cpu) selectValue(b, x, y int) int {
	if b == 1 {
		return x
	}
	return y
}

type circuitOps struct{ api frontend.API }

func (o circuitOps) constant(x int) frontend.Variable             { return x }
func (o circuitOps) add(x, y frontend.Variable) frontend.Variable { return o.api.Add(x, y) }
func (o circuitOps) mul(x, y frontend.Variable) frontend.Variable { return o.api.Mul(x, y) }
func (o circuitOps) equal(x, y frontend.Variable) frontend.Variable {
	return o.api.IsZero(o.api.Sub(x, y))
}

func (o circuitOps) less(x, y frontend.Variable) frontend.Variable {
	// Even an arbitrary admitted cache has lanes <=31. The second block's
	// inputs are <=33 and its scores are <= (66*33 + 33*66) < 2^14.
	digits := o.api.ToBinary(o.api.Add(1<<14, o.api.Sub(x, y)), 15)
	return o.api.Sub(1, digits[14])
}

func (o circuitOps) selectValue(b, x, y frontend.Variable) frontend.Variable {
	return o.api.Select(b, x, y)
}
