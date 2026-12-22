import QtQuick
import QtQuick.Shapes
import ".."

Shape {
    id: drawOnRoot
    objectName: "drawOnShape"
    preferredRendererType: Shape.CurveRenderer

    readonly property bool usesCurveRenderer: preferredRendererType === Shape.CurveRenderer

    property var effectData: null
    property real duration_ms: (effectData && effectData.duration_ms !== undefined) ? Number(effectData.duration_ms) : Theme.motionDurationDrawOn
    property string drawingKind: "highlight" // "highlight" or "marker"

    property real boxX: 0
    property real boxY: 0
    property real boxW: 0
    property real boxH: 0
    property real boxRadius: Theme.radiusMd

    property real centerX: 0
    property real centerY: 0
    property real arcRadius: 10.0

    property real strokeWidth: (drawingKind === "highlight") ? 2.5 : 2.0
    property color strokeColor: Theme.colorDrawingHighlight

    readonly property alias trimEnd: trimAnimation.to
    property alias animation: trimAnimation

    ShapePath {
        id: rectPath
        objectName: "rectPath"
        strokeWidth: (drawOnRoot.drawingKind === "highlight") ? drawOnRoot.strokeWidth : 0
        strokeColor: (drawOnRoot.drawingKind === "highlight") ? drawOnRoot.strokeColor : "transparent"
        fillColor: "transparent"
        capStyle: ShapePath.RoundCap
        joinStyle: ShapePath.RoundJoin
        trim.start: 0.0
        trim.end: 0.0

        NumberAnimation on trim.end {
            id: trimAnimation
            objectName: "trimAnimation"
            from: 0.0
            to: 1.0
            duration: Math.max(0, drawOnRoot.duration_ms)
            running: drawOnRoot.drawingKind === "highlight"
        }

        PathRectangle {
            x: drawOnRoot.boxX
            y: drawOnRoot.boxY
            width: drawOnRoot.boxW
            height: drawOnRoot.boxH
            radius: drawOnRoot.boxRadius
        }
    }

    ShapePath {
        id: arcPath
        objectName: "arcPath"
        strokeWidth: (drawOnRoot.drawingKind === "marker") ? drawOnRoot.strokeWidth : 0
        strokeColor: (drawOnRoot.drawingKind === "marker") ? drawOnRoot.strokeColor : "transparent"
        fillColor: "transparent"
        capStyle: ShapePath.RoundCap
        joinStyle: ShapePath.RoundJoin
        trim.start: 0.0
        trim.end: 0.0

        NumberAnimation on trim.end {
            id: arcTrimAnimation
            objectName: "arcTrimAnimation"
            from: 0.0
            to: 1.0
            duration: Math.max(0, drawOnRoot.duration_ms)
            running: drawOnRoot.drawingKind === "marker"
        }

        PathAngleArc {
            centerX: drawOnRoot.centerX
            centerY: drawOnRoot.centerY
            radiusX: drawOnRoot.arcRadius
            radiusY: drawOnRoot.arcRadius
            startAngle: 0
            sweepAngle: 360
        }
    }
}
