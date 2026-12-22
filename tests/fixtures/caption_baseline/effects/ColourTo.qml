import QtQuick

Item {
    id: colourToRoot
    objectName: "colourToEffect"

    property var effectData: null
    property color fromColor: "#10B981"
    property color targetColor: (effectData && effectData.colour !== undefined) ? effectData.colour : fromColor
    property real duration_ms: (effectData && effectData.duration_ms !== undefined) ? Number(effectData.duration_ms) : 800

    property color currentColor: fromColor

    ColorAnimation {
        id: colorAnim
        objectName: "colourToAnim"
        target: colourToRoot
        property: "currentColor"
        from: colourToRoot.fromColor
        to: colourToRoot.targetColor
        duration: Math.max(0, colourToRoot.duration_ms)
        running: true
    }
}
