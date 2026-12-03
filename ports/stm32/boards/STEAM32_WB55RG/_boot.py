# Frozen boot script for the STeaMi board: display the default idle eyes
# on both hard reset and soft reset so programs that do not use the screen
# still show a clean default visual.


def _steami_boot():
    try:
        from steami._boot import show_idle_eyes

        show_idle_eyes()
    except Exception:
        pass


_steami_boot()
del _steami_boot
