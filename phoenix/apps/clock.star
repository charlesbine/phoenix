# A simple clock applet

load("render.star", "render")
load("time.star", "time")

def main(config):
    display_time = config.get("display_time")
    if not display_time:
        timezone = config.get("timezone") or "America/New_York"
        display_time = time.now().in_location(timezone).format("15:04")

    return render.Root(
        delay = 500,
        child = render.Box(
            child = render.Animation(
                children = [
                    render.Text(
                        content = display_time,
                        font = "10x20", #"6x13",
                    ),
                    render.Text(
                        content = display_time.replace(":", " "),
                        font = "10x20", #"6x13",
                    ),
                ],
            ),
        ),
    )
