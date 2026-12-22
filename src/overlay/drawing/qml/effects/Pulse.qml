import QtQuick
import ".."

Item {
    id: pulseRoot
    objectName: "pulseEffect"

    property Item target: (parent && parent.parent && parent.parent.hasOwnProperty("drawingState")) ? parent.parent : parent
    property var effectData: null
    property bool animate: (typeof model !== "undefined" && model && model.animate !== undefined) ? Boolean(model.animate) : false
    property string drawingState: (typeof model !== "undefined" && model && model.drawingState) ? model.drawingState : "shown"
    property real period_ms: (effectData && effectData.period_ms !== undefined) ? Number(effectData.period_ms) : Theme.motionDurationPulse
    property real amount: (effectData && effectData.amount !== undefined) ? Number(effectData.amount) : 0.20

    readonly property bool isRunning: pulseAnim.running
    property alias animation: pulseAnim

    SequentialAnimation {
        id: pulseAnim
        objectName: "pulseAnim"
        loops: Animation.Infinite
        alwaysRunToEnd: true
        running: pulseRoot.animate && pulseRoot.drawingState !== "leaving"

        NumberAnimation {
            target: pulseRoot.target
            property: "scale"
            from: 1.0
            to: 1.0 + pulseRoot.amount
            duration: Math.max(0, pulseRoot.period_ms / 2)
            easing.type: Easing.InOutQuad // Theme.motionEasingStandard
        }

        NumberAnimation {
            target: pulseRoot.target
            property: "scale"
            from: 1.0 + pulseRoot.amount
            to: 1.0
            duration: Math.max(0, pulseRoot.period_ms / 2)
            easing.type: Easing.InOutQuad // Theme.motionEasingStandard
        }
    }
}
