import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

// "Describe it, get a model": typed words become a picture; the picture is changed by saying what to change
// ("remove the wheels", "paint it grey") until it is right; then it becomes the model. The picture comes
// first because it takes seconds and a model takes minutes.
Item {
    id: pane

    property color textColor
    property color accent
    property color lineColor

    readonly property bool working: backend.pictureState === "working"
    readonly property bool hasPicture: backend.pictureUrl.toString() !== ""
    readonly property var changes: backend.pictureChanges
    readonly property var refs: backend.pictureReferences

    function make() {
        if (words.text.trim() !== "" && !working && !backend.busy)
            backend.makePicture(words.text)
    }
    function change() {
        if (wish.text.trim() === "" || working || backend.busy || !hasPicture)
            return
        backend.changePicture(wish.text)
        wish.clear()
    }
    function focusWords() { words.forceActiveFocus() }
    onVisibleChanged: if (visible) focusWords()
    Component.onCompleted: if (visible) focusWords()
    // A picture has just arrived: the next thing to do is say what to change, so the keyboard goes there.
    Connections {
        target: backend
        function onPictureChanged() {
            if (pane.visible && pane.hasPicture && backend.pictureState === "ready")
                wish.forceActiveFocus()
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 24
        spacing: 12

        Label {
            text: "Describe what to make"
            color: pane.textColor
            font.pixelSize: 18
            font.weight: Font.DemiBold
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            TextField {
                id: words
                Layout.fillWidth: true
                placeholderText: pane.refs.length === 0 ? "A red fishing boat with a white cabin"
                    : pane.refs.length === 1 ? "Describe how to use the reference (e.g. this aircraft, wheels up, grey camo)"
                    : "Describe how to combine images 1–" + pane.refs.length + " (e.g. shape from image 1, paint from image 2)"
                enabled: !pane.working
                selectByMouse: true
                Accessible.name: "Description"
                onAccepted: pane.make()
            }
            Button {
                text: pane.hasPicture ? "New picture" : "Make picture"
                highlighted: !pane.hasPicture
                enabled: words.text.trim() !== "" && !pane.working && !backend.busy
                onClicked: pane.make()
            }
        }

        // Optional reference images passed to Qwen-Image-Edit alongside the description.
        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Button {
                text: "Add reference…"
                flat: true
                enabled: !pane.working && pane.refs.length < 4
                onClicked: backend.openReferenceDialog()
            }

            Repeater {
                model: pane.refs
                delegate: Rectangle {
                    required property var modelData
                    required property int index
                    width: 56
                    height: 56
                    radius: 4
                    color: "transparent"
                    border.color: pane.lineColor
                    clip: true

                    Image {
                        anchors.fill: parent
                        anchors.margins: 2
                        source: modelData
                        fillMode: Image.PreserveAspectFit
                        asynchronous: true
                        sourceSize.width: 112
                        Accessible.name: "Reference image " + (index + 1)
                    }

                    // Index badge so the user can refer to "image 1", "image 2" in the prompt.
                    Rectangle {
                        anchors { left: parent.left; bottom: parent.bottom; margins: 2 }
                        width: 16
                        height: 16
                        radius: 3
                        color: Qt.rgba(0, 0, 0, 0.72)
                        Label {
                            anchors.centerIn: parent
                            text: index + 1
                            color: "#ffffff"
                            font.pixelSize: 10
                            font.weight: Font.DemiBold
                        }
                    }

                    Rectangle {
                        anchors { right: parent.right; top: parent.top; margins: 2 }
                        width: 16
                        height: 16
                        radius: 8
                        visible: !pane.working
                        color: removeMouse.containsMouse ? pane.accent : Qt.rgba(0, 0, 0, 0.72)
                        Label {
                            anchors.centerIn: parent
                            text: "×"
                            color: "#ffffff"
                            font.pixelSize: 11
                            font.weight: Font.Bold
                        }
                        MouseArea {
                            id: removeMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: backend.removePictureReference(index)
                        }
                    }
                }
            }

            Button {
                text: "Clear"
                flat: true
                visible: pane.refs.length > 1
                enabled: !pane.working
                onClicked: backend.clearPictureReferences()
            }

            Label {
                Layout.fillWidth: true
                elide: Text.ElideRight
                color: pane.textColor
                opacity: 0.45
                font.pixelSize: 12
                text: pane.refs.length === 0
                    ? "Optional: add or drop up to 4 reference images to guide Qwen"
                    : ""
            }
        }

        // The picture, or what is happening while there is none.
        Rectangle {
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: 6
            color: "transparent"
            border.color: pane.lineColor

            Image {
                anchors.fill: parent
                anchors.margins: 8
                visible: pane.hasPicture
                source: backend.pictureUrl
                fillMode: Image.PreserveAspectFit
                asynchronous: true
                cache: false
                opacity: pane.working ? 0.35 : 1
                Accessible.name: "The picture"
            }

            ColumnLayout {
                anchors.centerIn: parent
                width: Math.min(parent.width - 48, 460)
                spacing: 10
                visible: pane.working || !pane.hasPicture

                Label {
                    Layout.fillWidth: true
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.Wrap
                    color: pane.textColor
                    opacity: pane.working ? 0.95 : 0.5
                    font.pixelSize: pane.working ? 15 : 16
                    text: pane.working || backend.pictureState === "failed" ? backend.pictureMessage
                        : "A picture is made from your words first.\nSay what to change until it is right, then the 3D model is built from it."
                }
                ProgressBar {
                    Layout.fillWidth: true
                    visible: pane.working
                    indeterminate: backend.pictureProgress < 0
                    value: Math.max(0, backend.pictureProgress)
                }
            }
        }

        // Changing the picture by saying what to change.
        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            visible: pane.hasPicture
            TextField {
                id: wish
                Layout.fillWidth: true
                placeholderText: "Say what to change: remove the wheels, paint it grey, show the other side"
                enabled: !pane.working && !backend.busy
                selectByMouse: true
                Accessible.name: "What to change"
                onAccepted: pane.change()
            }
            Button {
                text: "Change"
                enabled: wish.text.trim() !== "" && !pane.working && !backend.busy
                onClicked: pane.change()
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Button {
                text: "Undo"
                flat: true
                visible: pane.hasPicture
                enabled: pane.changes.length > 0 && !pane.working
                onClicked: backend.undoPictureChange()
            }
            Label {
                Layout.fillWidth: true
                elide: Text.ElideRight
                color: pane.textColor
                opacity: 0.6
                // why a button is off, what went wrong, or what the picture now shows
                text: backend.busy ? "A model is being made. Pictures can be made when it has finished."
                    : pane.hasPicture && backend.pictureState === "failed" ? backend.pictureMessage
                    : pane.changes.length > 0 ? "Changed: " + pane.changes.join(" · ")
                    : ""
            }
            Button {
                text: "Cancel"
                flat: true
                visible: pane.working
                onClicked: backend.cancelPicture()
            }
            Button {
                text: "Build the 3D model"
                highlighted: true
                visible: pane.hasPicture
                enabled: !pane.working && !backend.busy
                onClicked: backend.buildFromPicture()
            }
        }
    }
}
