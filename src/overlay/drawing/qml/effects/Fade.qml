import QtQuick
import ".."

Item {
    id: fadeRoot

    property Item target: parent
    property var effectData: null
    property string drawingState: (typeof model !== "undefined" && model && model.drawingState) ? model.drawingState : "shown"
    property real in_ms: (effectData && effectData.in_ms !== undefined) ? Number(effectData.in_ms) : Theme.motionDurationFadeIn
    property real out_ms: (effectData && effectData.out_ms !== undefined) ? Number(effectData.out_ms) : Theme.motionDurationFadeOut

    NumberAnimation {
        id: fadeInAnim
        objectName: "fadeInAnim"
        target: fadeRoot.target
        property: "opacity"
        from: 0.0
        to: 1.0
        duration: Math.max(0, fadeRoot.in_ms)
        easing.type: Easing.Linear // Theme.motionEasingLinear
    }

    NumberAnimation {
        id: fadeOutAnim
        objectName: "fadeOutAnim"
        target: fadeRoot.target
        property: "opacity"
        to: 0.0
        duration: Math.max(0, fadeRoot.out_ms)
        easing.type: Easing.Linear // Theme.motionEasingLinear
    }

    Component.onCompleted: {
        if (target) {
            target.opacity = 0.0
            if (drawingState === "leaving") {
                fadeOutAnim.from = target.opacity
                fadeOutAnim.start()
            } else {
                fadeInAnim.start()
            }
        }
    }

    onDrawingStateChanged: {
        if (drawingState === "leaving") {
            fadeInAnim.stop()
            if (target) {
                fadeOutAnim.from = target.opacity
                fadeOutAnim.start()
            }
        }
    }
}
