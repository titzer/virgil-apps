# Packing

Packs rectangles into a strip of fixed width, as short as possible, using a biased
random-key genetic algorithm (BRKGA). There is a benchmark and an animated web demo,
which share the same solver, `Brkga.v3`.

## Benchmark

    bin/compile.bash x86-64-darwin@o3 Packing
    CONFIGS=x86-64-darwin bin/run.bash test Packing
    out/x86-64-darwin@o3/Packing.x86-64-darwin@o3 <cut|random> <items> <instance-seed> <seed> <generations> [population] [strategy]

The work depends only on the arguments, and the output is the same on every target.

| Size | Arguments | Length reached (optimum 300) |
|---|---|---|
| tiny | `cut 10 1 1 8 50` | 337 |
| small | `cut 15 1 1 28` | 318 |
| large | `cut 25 1 1 100` | 319 |
| huge | `cut 50 1 1 350` | 319 |

This is meant to exercise the garbage collector. Rectangles are immutable objects and
free space is an immutable list, so nearly everything allocated dies at once, while the
population survives for a generation. At -O3, the large size allocates 436 MB:

| Heap | Collections | Average pause | Survival |
|---|---|---|---|
| 4 MB | 288 | 0.23 ms | 28% |
| 16 MB | 55 | 0.39 ms | 6.8% |
| 200 MB (default) | 4 | 2.8 ms | 0.5% |

## Web demo

    bin/compile-web.bash Packing
    python3 -m http.server

Then open http://localhost:8000/apps/Packing/web/.

## Method

- **Instances:** `cut` divides a 300 x 200 rectangle at random, so a perfect packing of
  length 300 is known to exist. `random` draws independent sides, and its bound, total
  area divided by width, may not be reachable.
- **Representation:** three random numbers per item: when to place it, by which rule, and
  which way around.
- **Decoding:** free space is kept as all maximal empty rectangles. One rule takes the
  leftmost position; the other takes the snuggest that does not lengthen the packing.
- **Search:** each generation keeps the best 10%, adds 15% new random individuals, and
  makes the rest by crossover, taking each number from the better parent 70% of the time.
  Only packings with different scores become parents.
- **Fitness:** length, then how far right the items lie on average.
- **Baselines:** `random` replaces crossover with random individuals. "Greedy" places the
  biggest items first, and is the best of four simple variants.
- **Validation:** `Packing.check` tests sizes, bounds and every pair for overlap, sharing
  no code with the decoder.

Mean length over 10 instances, for a population of 300 and 148 generations:

| Instance | BRKGA | random | greedy |
|---|---|---|---|
| cut, 10 items | 300.0 | 301.4 | 356.1 |
| cut, 25 items | 315.5 | 327.3 | 335.8 |
| cut, 50 items | 318.7 | 330.9 | 327.5 |
| random, 50 items | 435.9 | 451.2 | 444.4 |

## Limitations

The method follows J. F. Gonçalves and M. G. C. Resende, "A biased random-key genetic
algorithm for a 2D and 3D bin packing problem" (2012), including its 10%, 15% and 70%
settings, but is not a reproduction. The paper minimizes the number of fixed-size bins,
and uses other placement rules, a population of 30 per item, and five populations that
exchange their best. Results here are not comparable to published ones.
