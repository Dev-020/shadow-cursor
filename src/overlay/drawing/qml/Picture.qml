import QtQuick
import "effects"

Item {
    id: pictureRoot

    property var geometry: (typeof model !== "undefined" && model && model.geometry) ? model.geometry : ({x: 0, y: 0, w: 0, h: 0})
    property var props: (typeof model !== "undefined" && model && model.props) ? model.props : ({})
    property var effects: (typeof model !== "undefined" && model && model.effects) ? model.effects : []
    property string drawingState: (typeof model !== "undefined" && model && model.drawingState) ? model.drawingState : "shown"

    function findEffect(kind) {
        if (!effects) return null;
        for (var i = 0; i < effects.length; ++i) {
            if (effects[i].type === kind) return effects[i];
        }
        return null;
    }

    readonly property var fadeData: findEffect("fade")
    readonly property real picX: (geometry && geometry.x !== undefined) ? Number(geometry.x) : 0
    readonly property real picY: (geometry && geometry.y !== undefined) ? Number(geometry.y) : 0
    readonly property real picW: (geometry && geometry.w !== undefined) ? Number(geometry.w) : 0
    readonly property real picH: (geometry && geometry.h !== undefined) ? Number(geometry.h) : 0
    readonly property string fitMode: (props && props.fit) ? props.fit : "contain"
    readonly property var matrixData: (geometry && geometry.matrix && geometry.matrix.length === 9) ? geometry.matrix : null

    x: pictureRoot.matrixData ? 0 : pictureRoot.picX
    y: pictureRoot.matrixData ? 0 : pictureRoot.picY
    width: pictureRoot.matrixData ? (pictureRoot.picX + pictureRoot.picW) : pictureRoot.picW
    height: pictureRoot.matrixData ? (pictureRoot.picY + pictureRoot.picH) : pictureRoot.picH
    opacity: fadeEffect.opacity

    transform: [
        Matrix4x4 {
            id: projTransform
            matrix: {
                var m = pictureRoot.matrixData;
                if (!m) return Qt.matrix4x4();
                return Qt.matrix4x4(
                    m[0], m[3], 0, m[6],
                    m[1], m[4], 0, m[7],
                    0,    0,    1, 0,
                    m[2], m[5], 0, m[8]
                );
            }
        }
    ]

    Fade {
        id: fadeEffect
        effectData: pictureRoot.fadeData
        drawingState: pictureRoot.drawingState
    }

    Image {
        id: pictureImage
        x: pictureRoot.matrixData ? pictureRoot.picX : 0
        y: pictureRoot.matrixData ? pictureRoot.picY : 0
        width: pictureRoot.picW
        height: pictureRoot.picH
        asynchronous: false
        cache: false
        smooth: true
        mipmap: false
        fillMode: pictureRoot.fitMode === "stretch" ? Image.Stretch : Image.PreserveAspectFit
        source: (typeof model !== "undefined" && model && model.imageUrl) ? model.imageUrl : ""
    }
}
