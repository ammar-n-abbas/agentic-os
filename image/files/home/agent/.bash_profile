[ -f ~/.bashrc ] && . ~/.bashrc

# On tty1, Agentic OS boots straight into its console.
if [ "$(tty)" = "/dev/tty1" ]; then
    setterm --blank 0 --powersave off 2>/dev/null
    clear
    echo "Agentic OS is starting..."
    for i in $(seq 1 90); do
        [ -f ~/.aos/token ] && break
        sleep 1
    done
    aos console --home ~ --show-dashboard
    clear
    echo "You left the Agentic OS console. Type 'aos console' to return,"
    echo "or 'exit' to restart it."
fi
