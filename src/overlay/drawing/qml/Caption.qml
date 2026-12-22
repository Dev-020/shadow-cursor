import QtQuick
import "."
import "effects"

Item {
    id: captionRoot

    property var props: (typeof model !== "undefined" && model && model.props) ? model.props : ({})
    property string drawingId: (typeof model !== "undefined" && model && model.drawingId) ? model.drawingId : ""
    property int slot: (typeof model !== "undefined" && model && model.slot !== undefined) ? Number(model.slot) : 0
    property string fontFamily: (typeof root !== "undefined" && root && root.fontFamily) ? root.fontFamily : Theme.fontFamilyUi
    property real viewWidth: (typeof root !== "undefined" && root && root.viewWidth) ? root.viewWidth : (parent ? parent.width : 1920)
    property string primaryColor: (typeof root !== "undefined" && root && root.primaryColor) ? root.primaryColor : Theme.colorDrawingCaptionPlate
    property real captionFontPx: (typeof root !== "undefined" && root && root.captionFontPx !== undefined) ? root.captionFontPx : Theme.fontSize3xl
    property var effects: (typeof model !== "undefined" && model && model.effects) ? model.effects : []
    property string drawingState: (typeof model !== "undefined" && model && model.drawingState) ? model.drawingState : "shown"

    function findEffect(kind) {
        if (!effects) return null;
        for (var i = 0; i < effects.length; ++i) {
            if (effects[i].type === kind) return effects[i];
        }
        return null;
    }

    readonly property string captionText: props && props.text ? String(props.text) : ""
    readonly property real maxAvailableWidth: Math.max(200, viewWidth - 120)

    readonly property var fadeData: findEffect("fade")
    readonly property var colourToData: findEffect("colour_to")

    readonly property color borderColor: (colourToData && colourToLoader.item) ? colourToLoader.item.currentColor : captionRoot.primaryColor

    width: captionTextItem.contentWidth + 40
    height: captionTextItem.implicitHeight + 20
    x: (viewWidth - width) / 2
    y: {
        if (typeof root !== "undefined" && root && root.captionHeights) {
            var ch = root.captionHeights;
            var curY = 24.0;
            for (var s = 0; s < slot; ++s) {
                var slotH = height;
                for (var cid in ch) {
                    var entry = ch[cid];
                    if (entry && entry.slot === s && !entry.leaving) {
                        slotH = entry.height;
                        break;
                    }
                }
                curY += slotH + 6.0;
            }
            return curY;
        }
        return 24.0 + slot * (height + 6.0);
    }

    function _updateHeightRegistration() {
        if (typeof root !== "undefined" && root && typeof root.registerCaptionHeight === "function" && drawingId) {
            root.registerCaptionHeight(drawingId, slot, height, drawingState);
        }
    }

    onHeightChanged: _updateHeightRegistration()
    onSlotChanged: _updateHeightRegistration()
    onDrawingStateChanged: _updateHeightRegistration()

    Component.onCompleted: _updateHeightRegistration()

    Component.onDestruction: {
        if (typeof root !== "undefined" && root && typeof root.unregisterCaptionHeight === "function" && drawingId) {
            root.unregisterCaptionHeight(drawingId);
        }
    }

    Behavior on y {
        NumberAnimation {
            duration: Theme.motionDurationQuick
            easing.type: Easing.OutCubic // Theme.motionEasingEnter
        }
    }

    // Drop shadow at offset (0, 2), grown by 0.75 for pen stroke matching
    Rectangle {
        x: -0.75
        y: 1.25
        width: captionRoot.width + 1.5
        height: captionRoot.height + 1.5
        radius: Theme.radiusMd + 0.75
        color: Qt.rgba(Theme.colorShadow.r, Theme.colorShadow.g, Theme.colorShadow.b, Theme.opacityShadowSoft)
        antialiasing: true
    }

    // Main background plate, grown by 0.75 for pen stroke matching
    Rectangle {
        id: plateRectangle
        x: -0.75
        y: -0.75
        width: captionRoot.width + 1.5
        height: captionRoot.height + 1.5
        radius: Theme.radiusMd + 0.75
        color: Qt.rgba(Theme.colorDrawingPlate.r, Theme.colorDrawingPlate.g, Theme.colorDrawingPlate.b, Theme.opacityPlate)
        border.width: 1.5
        border.color: captionRoot.borderColor
        antialiasing: true

        Fade {
            id: fadeEffect
            target: captionRoot
            effectData: captionRoot.fadeData
            drawingState: captionRoot.drawingState
        }

        Loader {
            id: colourToLoader
            active: captionRoot.colourToData !== null
            sourceComponent: ColourTo {
                effectData: captionRoot.colourToData
                fromColor: captionRoot.primaryColor
            }
        }

        NoteText {
            id: captionTextItem
            anchors.centerIn: parent
            isCaption: true
            segments: (typeof model !== "undefined" && model && model.segments) ? model.segments : (captionRoot.captionText ? [{ kind: "text", text: captionRoot.captionText }] : [])
            maxWidth: captionRoot.maxAvailableWidth
            fontFamily: captionRoot.fontFamily
            fontPixelSize: captionRoot.captionFontPx
            fontWeight: Theme.fontWeightMedium
            textColor: Theme.colorDrawingText
        }
    }
}
