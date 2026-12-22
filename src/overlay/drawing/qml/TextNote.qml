import QtQuick
import "."
import "effects"

Item {
    id: textNoteRoot

    property var props: (typeof model !== "undefined" && model && model.props) ? model.props : ({})
    property var geometry: (typeof model !== "undefined" && model && model.geometry) ? model.geometry : ({})
    property var segments: (typeof model !== "undefined" && model && model.segments) ? model.segments : []
    property var effects: (typeof model !== "undefined" && model && model.effects) ? model.effects : []
    property string drawingState: (typeof model !== "undefined" && model && model.drawingState) ? model.drawingState : "shown"

    property string fontFamily: (typeof root !== "undefined" && root && root.fontFamily) ? root.fontFamily : Theme.fontFamilyUi
    property real viewWidth: (typeof root !== "undefined" && root && root.viewWidth) ? root.viewWidth : (parent ? parent.width : 1920)
    property real viewHeight: (typeof root !== "undefined" && root && root.height) ? root.height : (parent ? parent.height : 1080)

    property int outlineMaxChars: (typeof root !== "undefined" && root && root.textNoteOutlineMaxChars !== undefined) ? root.textNoteOutlineMaxChars : 40
    property real maxNoteWidth: (typeof root !== "undefined" && root && root.textNoteMaxWidth !== undefined) ? root.textNoteMaxWidth : 420
    property real noteFontPx: (typeof root !== "undefined" && root && root.textNoteFontPx !== undefined) ? root.textNoteFontPx : 15
    property color defaultColor: (typeof root !== "undefined" && root && root.textNoteColor !== undefined) ? root.textNoteColor : Theme.colorDrawingText

    function findEffect(kind) {
        if (!effects) return null;
        for (var i = 0; i < effects.length; ++i) {
            if (effects[i].type === kind) return effects[i];
        }
        return null;
    }

    readonly property color noteColor: (props && props.color) ? props.color : textNoteRoot.defaultColor

    readonly property bool isPlate: {
        if (noteTextItem.hasFormula) return true;
        var style = (props && props.style) ? String(props.style).toLowerCase() : "auto";
        if (style === "plate") return true;
        if (style === "outline") return false;
        var text = (props && props.text) ? String(props.text) : "";
        if (text.length > textNoteRoot.outlineMaxChars || text.indexOf("\n") !== -1) return true;
        return false;
    }

    readonly property real targetX: (geometry && geometry.x !== undefined) ? Number(geometry.x) : 0
    readonly property real targetY: (geometry && geometry.y !== undefined) ? Number(geometry.y) : 0

    width: isPlate ? (noteTextItem.width + 24) : noteTextItem.width
    height: isPlate ? (noteTextItem.height + 16) : noteTextItem.height

    x: (viewWidth > width) ? Math.min(targetX, viewWidth - width) : 0
    y: (viewHeight > height) ? Math.min(targetY, viewHeight - height) : 0

    // Drop shadow (plate only)
    Rectangle {
        visible: textNoteRoot.isPlate
        x: -0.75
        y: 1.25
        width: textNoteRoot.width + 1.5
        height: textNoteRoot.height + 1.5
        radius: Theme.radiusMd + 0.75
        color: Qt.rgba(Theme.colorShadow.r, Theme.colorShadow.g, Theme.colorShadow.b, Theme.opacityShadowSoft)
        antialiasing: true
    }

    // Plate background
    Rectangle {
        id: plateRect
        visible: textNoteRoot.isPlate
        x: -0.75
        y: -0.75
        width: textNoteRoot.width + 1.5
        height: textNoteRoot.height + 1.5
        radius: Theme.radiusMd + 0.75
        color: Qt.rgba(Theme.colorDrawingPlate.r, Theme.colorDrawingPlate.g, Theme.colorDrawingPlate.b, Theme.opacityPlate)
        border.width: 1.5
        border.color: Qt.rgba(textNoteRoot.noteColor.r, textNoteRoot.noteColor.g, textNoteRoot.noteColor.b, Theme.opacityNoteBorder)
        antialiasing: true
    }

    Fade {
        id: fadeEffect
        target: textNoteRoot
        effectData: findEffect("fade")
        drawingState: textNoteRoot.drawingState
    }

    NoteText {
        id: noteTextItem
        x: textNoteRoot.isPlate ? 12 : 0
        y: textNoteRoot.isPlate ? 8 : 0
        segments: textNoteRoot.segments
        maxWidth: textNoteRoot.maxNoteWidth
        fontFamily: textNoteRoot.fontFamily
        fontPixelSize: textNoteRoot.noteFontPx
        textColor: textNoteRoot.noteColor
        textStyle: textNoteRoot.isPlate ? Text.Normal : Text.Outline
        styleColor: Theme.colorDrawingPlate
    }
}
