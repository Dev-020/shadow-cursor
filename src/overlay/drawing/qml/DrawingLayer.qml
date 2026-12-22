import QtQuick
import "."

Item {
    id: root
    anchors.fill: parent

    required property var drawingModel
    property string fontFamily: Theme.fontFamilyUi
    property real viewWidth: width
    property string primaryColor: Theme.colorDrawingCaptionPlate

    property int textNoteOutlineMaxChars: 40
    property real textNoteMaxWidth: 420
    property real textNoteFontPx: 15
    property color textNoteColor: Theme.colorDrawingText
    property real captionFontPx: Theme.fontSize3xl

    property var captionHeights: ({})
    function registerCaptionHeight(id, slot, h, state) {
        if (!id) return;
        var prev = captionHeights[id];
        var isLeaving = (state === "leaving");
        if (!prev || prev.slot !== slot || prev.height !== h || prev.leaving !== isLeaving) {
            var copy = Object.assign({}, captionHeights);
            copy[id] = { slot: slot, height: h, leaving: isLeaving };
            captionHeights = copy;
        }
    }
    function unregisterCaptionHeight(id) {
        if (!id) return;
        if (captionHeights[id] !== undefined) {
            var copy = Object.assign({}, captionHeights);
            delete copy[id];
            captionHeights = copy;
        }
    }

    // The spotlights' dim, under every drawing. The spotlight rows themselves load no delegate.
    SpotlightDim {
        spotlightPath: root.drawingModel.spotlightPath
        spotlightOpacity: root.drawingModel.spotlightOpacity
    }

    Repeater {
        id: repeater
        model: root.drawingModel

        Loader {
            id: loader
            source: {
                if (model.kind === "marker") return "Marker.qml"
                if (model.kind === "highlight") return "Highlight.qml"
                if (model.kind === "text") return "TextNote.qml"
                if (model.kind === "caption") return "Caption.qml"
                if (model.kind === "image") return "Picture.qml"
                if (model.kind === "group") return "Group.qml"
                if (model.kind === "line" || model.kind === "path"
                    || model.kind === "ellipse" || model.kind === "mark") return "Stroke.qml"
                return ""
            }
        }
    }
}
