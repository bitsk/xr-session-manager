# SPDX-License-Identifier: GPL-3.0-or-later
"""Own the active scanout GPU minimum while a native KMS seat is displaying."""
from pathlib import Path
import time


class DisplayClock:
    def __init__(self, card, state):
        self.card = Path(card).resolve(strict=True).name
        gpu = [path for path in Path('/sys/class/devfreq').iterdir()
               if (path / 'device/of_node/compatible').is_file() and
               b'qcom,adreno' in (path / 'device/of_node/compatible').read_bytes().split(b'\0')]
        if len(gpu) != 1:
            raise RuntimeError('Expected one render GPU with devfreq')
        self.minimum = gpu[0] / 'min_freq'
        frequencies = sorted(map(int, (gpu[0] / 'available_frequencies').read_text().split()))
        self.floor = frequencies[len(frequencies) // 2]
        self.state = state
        self.applied = False
        self.next_check = 0

    def poll(self, native):
        now = time.monotonic()
        if native and now < self.next_check:
            return
        self.next_check = now + .5
        active = native and any(
            (connector / 'enabled').read_text().strip() == 'enabled'
            and (connector / 'dpms').read_text().strip() == 'On'
            for connector in Path('/sys/class/drm').glob(self.card + '-*'))
        if active and not self.applied:
            # min_freq reads all PM QoS votes, including temporary MSM boosts.
            # This board profile owns the userspace vote. Release it with zero.
            temp = self.state.with_suffix('.tmp')
            temp.write_text(str(self.minimum))
            temp.replace(self.state)
            self.minimum.write_text(str(self.floor))
            self.applied = True
        elif not active and self.applied:
            restore(self.state)
            self.applied = False


def restore(state):
    if state.exists():
        Path(state.read_text()).write_text('0')
        state.unlink()


if __name__ == '__main__':
    import sys
    restore(Path(sys.argv[1]))
