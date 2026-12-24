import QtQuick
import org.kde.plasma.plasmoid
import org.kde.kirigami as Kirigami
import org.kde.plasma.plasma5support as P5Support

PlasmoidItem {
    id: root

    // Parsed output of fetch_usage.py: { fetchedAt, providers: [...] }
    property var usage: null
    property bool loading: false
    property string lastError: ""
    property bool ready: false

    // Smallest remaining percentage across every window of every provider,
    // or -1 when nothing is known yet. Drives the tray icon.
    readonly property real worstRemaining: {
        if (!usage || !usage.providers)
            return -1;
        let worst = -1;
        for (const p of usage.providers) {
            for (const w of (p.windows || [])) {
                const left = 100 - w.usedPercent;
                if (worst < 0 || left < worst)
                    worst = left;
            }
        }
        return worst;
    }

    // Parsed output of token_stats.py: { generatedAt, scanning, daily, periods }
    property var tokens: null
    property bool tokensLoading: false
    property string tokensError: ""

    function scriptCommand(name, niced) {
        const path = Qt.resolvedUrl("../code/" + name).toString().replace(/^file:\/\//, "");
        // The token scan reads large log files, so it runs at idle priority.
        return (niced ? "nice -n 10 ionice -c 3 " : "") + "python3 -I '" + path.replace(/'/g, "'\\''") + "'";
    }
    function shellQuote(value) {
        return "'" + String(value).replace(/'/g, "'\\''") + "'";
    }

    readonly property string command: {
        let cmd = scriptCommand("fetch_usage.py", false);
        if (!Plasmoid.configuration.claudeEnabled)
            cmd += " --no-claude";
        if (!Plasmoid.configuration.codexEnabled)
            cmd += " --no-codex";
        if (!Plasmoid.configuration.geminiEnabled)
            cmd += " --no-gemini";
        if (Plasmoid.configuration.proxyEnabled)
            cmd += " --proxy-url " + shellQuote(Plasmoid.configuration.proxyUrl)
                + " --proxy-key-file " + shellQuote(Plasmoid.configuration.proxyKeyFile);
        return cmd;
    }
    // Every instance of the widget polls on its own, so a refresh nobody asked
    // for by hand takes over what another one fetched in the last minute.
    readonly property string sharedCommand: command + " --max-age 60"
    readonly property bool hasSources: Plasmoid.configuration.claudeEnabled
        || Plasmoid.configuration.codexEnabled || Plasmoid.configuration.geminiEnabled
        || Plasmoid.configuration.proxyEnabled
    readonly property string tokensCommand: scriptCommand("token_stats.py", true)

    onCommandChanged: {
        usage = null;
        lastError = "";
        if (ready)
            refresh();
    }

    Component.onCompleted: {
        ready = true;
        refresh(true);
    }

    function refreshTokens() {
        if (tokensLoading)
            return;
        tokensLoading = true;
        tokenSource.connectSource(tokensCommand);
    }

    P5Support.DataSource {
        id: tokenSource
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            disconnectSource(source);
            root.tokensLoading = false;
            try {
                root.tokens = JSON.parse(data["stdout"]);
                root.tokensError = "";
            } catch (e) {
                root.tokensError = (data["stderr"] || "").trim() || i18n("The helper script returned invalid output");
            }
        }
    }

    function refresh(shared) {
        if (loading)
            return;
        loading = true;
        executable.connectSource(shared ? sharedCommand : command);
    }

    P5Support.DataSource {
        id: executable
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            disconnectSource(source);
            root.loading = false;
            // A settings change can arrive while the previous fetch is running.
            if (source !== root.command && source !== root.sharedCommand) {
                root.refresh();
                return;
            }
            try {
                root.usage = JSON.parse(data["stdout"]);
                root.lastError = "";
            } catch (e) {
                root.lastError = (data["stderr"] || "").trim() || i18n("The helper script returned invalid output");
            }
        }
    }

    Timer {
        interval: 5 * 60 * 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: {
            root.refresh(true);
            root.refreshTokens();
        }
    }

    // Refresh whenever the popup opens so the numbers are at most a minute old.
    onExpandedChanged: {
        if (expanded) {
            refresh(true);
            refreshTokens();
        }
    }

    Plasmoid.icon: "speedometer"
    toolTipMainText: i18n("Agents Usage")
    toolTipSubText: {
        if (!usage || !usage.providers)
            return loading ? i18n("Loading…") : lastError;
        return usage.providers.map(p => {
            const windows = (p.windows || []).filter(w => !w.secondary || Number(w.usedPercent) > 0);
            const shown = windows.length ? windows : (p.windows || []);
            const parts = shown.map(w => {
                let label = w.key === "session" ? i18n("5 hours") : w.key === "daily" ? i18n("Daily") : w.key === "monthly" ? i18n("Monthly") : i18n("Weekly");
                if (w.model)
                    label += " · " + w.model;
                return i18nc("tooltip, e.g. 5 hours: 76% left", "%1: %2% left", label, Math.round(100 - w.usedPercent));
            });
            return p.name + ": " + (parts.length ? parts.join(", ") : (p.errorCode ? i18n("unavailable") : i18n("no data")));
        }).join("\n");
    }

    switchWidth: Kirigami.Units.gridUnit * 12
    switchHeight: Kirigami.Units.gridUnit * 12

    compactRepresentation: CompactRepresentation {}
    fullRepresentation: FullRepresentation {}
}
