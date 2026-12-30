"""Single GPU, one outstanding I/O and one ready job. Synthetic seconds only."""

from dataclasses import dataclass
from itertools import product


@dataclass(frozen=True)
class Timeline:
    resume_a: int
    finish_a: int
    finish_b: int

    @property
    def wall(self):
        return max(self.finish_a, self.finish_b)


def compare(wait, restore, *, save=5, cooldown=45, other=235, tail=140):
    """t=0 is A's request. B runs to completion. A reloads after both B and I/O."""
    hold = Timeline(wait, wait + tail, wait + tail + other)
    finish_b = save + other
    resume = max(wait, finish_b) + cooldown + restore
    switch = Timeline(resume, resume + tail, finish_b)
    return hold, switch


def check():
    for wait, restore, save, other in product(
        range(601), (0, 5, 30, 90), (0, 5, 30), (0, 60, 235, 480)
    ):
        hold, switch = compare(wait, restore, save=save, other=other)
        assert hold.wall - switch.wall == min(wait - save, other) - 45 - restore
        assert switch.resume_a >= max(wait, switch.finish_b)
        assert switch.finish_a - hold.finish_a == switch.resume_a - wait
        if wait <= 10 or other <= 45 + restore:
            assert switch.wall >= hold.wall


if __name__ == "__main__":
    check()
    print("wait restore hold_wall switch_wall saved A_resume_delay B_finish_gain")
    for wait, restore in product((10, 60, 80, 120, 300), (5, 30, 90)):
        hold, switch = compare(wait, restore)
        print(
            wait,
            restore,
            hold.wall,
            switch.wall,
            hold.wall - switch.wall,
            switch.resume_a - hold.resume_a,
            hold.finish_b - switch.finish_b,
        )
