"""Exit a disposable installer process immediately at an actual file boundary."""

import os


def install_interrupt(event, filename, occurrence):
    seen = 0

    def interrupt(phase, path):
        nonlocal seen
        if phase == event and os.path.basename(os.fsdecode(path)) == filename:
            seen += 1
            if seen == int(occurrence):
                os._exit(86)

    replace = os.replace
    unlink = os.unlink

    def replace_boundary(source, destination, *args, **kwargs):
        interrupt("before_replace", destination)
        result = replace(source, destination, *args, **kwargs)
        interrupt("after_replace", destination)
        return result

    def unlink_boundary(path, *args, **kwargs):
        interrupt("before_unlink", path)
        result = unlink(path, *args, **kwargs)
        interrupt("after_unlink", path)
        return result

    os.replace = replace_boundary
    os.unlink = unlink_boundary


if spec := os.environ.get("TEST_INSTALL_INTERRUPT"):
    install_interrupt(*spec.split(":"))
