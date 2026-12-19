# A full Linux desktop for agents to drive: XFCE on a virtual X display, with
# Firefox, a terminal, a file manager and a text editor. You watch (and can take
# over) through noVNC at http://localhost:6080.
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb x11vnc novnc websockify \
        xfce4 xfce4-terminal thunar mousepad dbus-x11 \
        firefox-esr \
        xdotool imagemagick \
        python3 python3-pip ca-certificates curl \
        fonts-dejavu-core fonts-noto-color-emoji \
    && apt-get purge -y xfce4-power-manager xfce4-screensaver light-locker 2>/dev/null || true \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -s /bin/bash agent && mkdir -p /home/agent/workspace && \
    mkdir -p /home/agent/.config/xfce4 && \
    printf 'WebBrowser=firefox\nTerminalEmulator=xfce4-terminal\nFileManager=thunar\n' \
        > /home/agent/.config/xfce4/helpers.rc && \
    chown -R agent:agent /home/agent
# Skip Firefox's first-run and default-browser prompts.
RUN mkdir -p /usr/lib/firefox-esr/distribution && printf '%s' \
    '{"policies":{"DontCheckDefaultBrowser":true,"DisableTelemetry":true,"OverrideFirstRunPage":"","OverridePostUpdatePage":"","NoDefaultBookmarks":true,"NewTabPage":false,"Homepage":{"URL":"about:blank","StartPage":"homepage","Locked":true},"FirefoxHome":{"Search":false,"TopSites":false,"SponsoredTopSites":false,"Highlights":false,"Pocket":false,"SponsoredPocket":false,"Snippets":false,"Locked":true},"FirefoxSuggest":{"WebSuggestions":false,"SponsoredSuggestions":false,"ImproveSuggest":false,"Locked":true}}}' \
    > /usr/lib/firefox-esr/distribution/policies.json
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh

USER agent
WORKDIR /home/agent
ENV DISPLAY=:1 HOME=/home/agent
EXPOSE 6080
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
