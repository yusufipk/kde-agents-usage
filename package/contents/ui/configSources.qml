import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.kcmutils as KCM

KCM.SimpleKCM {
    id: page

    property alias cfg_claudeEnabled: claude.checked
    property alias cfg_codexEnabled: codex.checked
    property alias cfg_geminiEnabled: gemini.checked
    property alias cfg_proxyEnabled: proxy.checked
    property alias cfg_proxyUrl: url.text
    property alias cfg_proxyKeyFile: keyFile.text
    property bool cfg_claudeEnabledDefault
    property bool cfg_codexEnabledDefault
    property bool cfg_geminiEnabledDefault
    property bool cfg_proxyEnabledDefault
    property string cfg_proxyUrlDefault
    property string cfg_proxyKeyFileDefault

    Kirigami.FormLayout {

        QQC2.CheckBox {
            id: claude
            Kirigami.FormData.label: i18n("Local logins")
            text: i18n("Claude Code")
        }

        QQC2.CheckBox {
            id: codex
            text: i18n("Codex CLI")
        }

        QQC2.CheckBox {
            id: gemini
            text: i18n("Gemini")
        }

        QQC2.CheckBox {
            id: proxy
            Kirigami.FormData.label: i18n("Remote quotas")
            text: i18n("CLI Proxy API")
        }

        QQC2.TextField {
            id: url
            Kirigami.FormData.label: i18n("Panel address")
            Layout.fillWidth: true
            enabled: proxy.checked
            placeholderText: "http://server:8317"
            inputMethodHints: Qt.ImhUrlCharactersOnly
        }

        QQC2.TextField {
            id: keyFile
            Kirigami.FormData.label: i18n("Management key file")
            Layout.fillWidth: true
            enabled: proxy.checked
            placeholderText: "~/.config/agents-usage/management-key"
        }

        QQC2.Label {
            Layout.fillWidth: true
            Layout.maximumWidth: Kirigami.Units.gridUnit * 28
            text: i18n("Enter the panel's management key in a text file readable only by you (chmod 600). Use the management key, not a model API key. The widget stores only the file path.")
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
        }

        QQC2.Label {
            Layout.fillWidth: true
            Layout.maximumWidth: Kirigami.Units.gridUnit * 28
            text: i18n("Shows enabled Codex and Claude accounts on the server, including quota reset times. HTTP sends the management key without encryption; use it only on a trusted network or choose HTTPS. Token statistics still come from local logs.")
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
        }
    }
}
