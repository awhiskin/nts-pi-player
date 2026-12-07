import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtWebSockets
import "."

// Native port of frontend/carousel.js. Same WebSocket protocol, same
// gesture model, same layout — rendered by Qt Quick on the GPU instead of
// Chromium. Sections below mirror the JS file so the two are easy to
// diff when one of them changes.
Window {
    id: win
    required property string backendUrl
    required property int uiRotation
    required property bool startFullscreen

    // Windowed (desktop dev) size matches the rotated panel's logical size.
    width: uiRotation === 90 || uiRotation === 270 ? 480 : 853
    height: uiRotation === 90 || uiRotation === 270 ? 853 : 480
    visible: true
    visibility: startFullscreen ? Window.FullScreen : Window.Windowed
    color: Theme.ink
    title: "NTS"

    // ── constants (carousel.js) ─────────────────────────────────
    readonly property int pressHoldMs: 500
    readonly property int pagePrefetchThreshold: 5
    readonly property int volumeStep: 5
    readonly property int volumePeekMs: 750
    readonly property int pressHeldWatchdogMs: 30000

    readonly property var topPages: [
        { id: "now-playing", kind: "now-playing", label: "NOW PLAYING" },
        { id: "channel-1",   kind: "channel",     label: "CHANNEL 1", deck: "live", channelId: "channel-1" },
        { id: "channel-2",   kind: "channel",     label: "CHANNEL 2", deck: "live", channelId: "channel-2" },
        { id: "explore-1",   kind: "explore",     label: "EXPLORE",   deck: "explore", slice: [0, 2] },
        { id: "explore-2",   kind: "explore",     label: "EXPLORE",   deck: "explore", slice: [2, 4] },
        { id: "explore-3",   kind: "explore",     label: "EXPLORE",   deck: "explore", slice: [4, 6] }
    ]

    // ── navigation state ────────────────────────────────────────
    property int pageIndex: 0
    property var itemCursors: ({})
    property int cursorRev: 0
    // Drilled-in decks: [{ deck, cursor, item }]. Empty = top level.
    property var deckStack: []
    readonly property bool atTop: deckStack.length === 0
    // "passive" (fullscreen, rotate = volume) | "interactive"
    property string npMode: "passive"
    property bool pressHeld: false
    property bool pressHeldTwisted: false

    readonly property bool npPassive: atTop && topPages[pageIndex].kind === "now-playing" && npMode === "passive"

    function cursorFor(pageId) { cursorRev; return itemCursors[pageId] || 0 }
    function setCursor(pageId, v) { itemCursors[pageId] = v; cursorRev++ }

    function pageVisibleCards(page) {
        const cards = Store.cards(page.deck)
        if (!cards) return null
        return page.slice ? cards.slice(page.slice[0], page.slice[1]) : cards
    }

    // ── cursor / encoder ────────────────────────────────────────
    function moveCursor(direction) {
        if (atTop) moveTopCursor(direction)
        else moveDeckCursor(direction)
    }

    function moveTopCursor(direction) {
        const page = topPages[pageIndex]
        const delta = direction === "next" ? 1 : -1

        if (page.kind === "now-playing" && npMode === "passive") {
            adjustVolume(delta * volumeStep)
            return
        }
        if (page.kind === "list" || page.kind === "explore") {
            const items = pageVisibleCards(page)
            if (items && items.length) {
                const next = cursorFor(page.id) + delta
                if (next >= 0 && next < items.length) {
                    setCursor(page.id, next)
                    maybePrefetchTopPage(page)
                    return
                }
            }
        }
        const newPage = pageIndex + delta
        if (newPage >= 0 && newPage < topPages.length) pageIndex = newPage
    }

    function moveDeckCursor(direction) {
        const entry = deckStack[deckStack.length - 1]
        const cards = Store.cards(entry.deck)
        if (!cards || !cards.length) return
        const delta = direction === "next" ? 1 : -1
        const next = Math.max(0, Math.min(cards.length - 1, entry.cursor + delta))
        if (next === entry.cursor) return
        entry.cursor = next
        entry.item.focused = next
        maybePrefetchDeck(entry)
    }

    // ── click / long-press ──────────────────────────────────────
    function click() {
        if (atTop) clickTop()
        else {
            const entry = deckStack[deckStack.length - 1]
            const cards = Store.cards(entry.deck)
            if (cards && cards.length) triggerCard(cards[entry.cursor])
        }
    }

    function clickTop() {
        const page = topPages[pageIndex]
        if (page.kind === "now-playing") {
            npMode = npMode === "interactive" ? "passive" : "interactive"
            return
        }
        if (page.kind === "channel") {
            const cards = Store.cards("live") || []
            const target = cards.find(c => c.id === page.channelId)
            if (target) triggerCard(target)
            return
        }
        const items = pageVisibleCards(page)
        if (!items || !items.length) return
        triggerCard(items[cursorFor(page.id)])
    }

    function triggerCard(card) {
        if (!card) return
        if (card.kind === "enter-deck") {
            enterDeck(card.deck, card.label)
        } else if (card.kind === "play") {
            const np = Store.np
            const sameAsCurrent = card.id === np.card_id && (np.state === "playing" || np.state === "loading")
            if (!sameAsCurrent) {
                sendAction({ type: "play", card_id: card.id, queue: queueForCurrentContext() })
                optimisticNowPlaying(card)
            }
            goToTopLevel()
        }
    }

    // Show the picked card on Now Playing immediately, mirroring what
    // backend _handle_play will broadcast. Without this the fade to NP
    // starts on the *previous* track's artwork and hard-swaps mid-fade
    // when the backend's now_playing lands. The backend's message then
    // overwrites this with the same values.
    function optimisticNowPlaying(card) {
        const id = card.id || ""
        const live = id === "channel-1" || id === "channel-2"
        const kind = live ? "live" : id.startsWith("mixtape:") ? "mixtape"
                   : id.startsWith("episode:") ? "episode" : ""
        Store.np = Object.assign({}, Store.np, {
            state: "loading",
            title: live ? (card.subtitle || card.label || "") : (card.label || ""),
            subtitle: live ? "" : (card.subtitle || ""),
            time_range: card.time_range || "",
            location: card.location || "",
            artwork: card.artwork || Store.np.artwork,
            elapsed: null, duration: null, paused: false,
            is_live: live || kind === "mixtape",
            card_kind: kind,
            card_id: id
        })
    }

    function queueForCurrentContext() {
        let cards
        if (atTop) {
            const page = topPages[pageIndex]
            if (!page.deck) return []
            cards = Store.cards(page.deck)
        } else {
            cards = Store.cards(deckStack[deckStack.length - 1].deck)
        }
        if (!cards) return []
        return cards.filter(c => c.kind === "play").map(c => c.id)
    }

    function backGesture() {
        if (atTop) {
            const page = topPages[pageIndex]
            if (page.kind === "now-playing") {
                const np = Store.np
                if (np.state === "playing" || np.paused) sendAction({ type: np.paused ? "resume" : "pause" })
                return
            }
            goToTopLevel("interactive")
            return
        }
        const s = deckStack.slice()
        s.pop()
        deckStack = s
        stack.pop()
    }

    function enterDeck(deckId, label) {
        if (label) Store.deckTitles[deckId] = label
        if (!Store.cards(deckId)) send({ type: "request_deck", deck_id: deckId, offset: 0 })
        const item = stack.push(listPageComponent, {
            deckId: deckId,
            title: Store.deckLabel(deckId),
            focused: 0,
            showLoadingMore: true
        })
        deckStack = deckStack.concat([{ deck: deckId, cursor: 0, item: item }])
    }

    function goToTopLevel(targetMode) {
        const wasOnNp = atTop && pageIndex === 0
        const wasDrilled = !atTop
        npMode = targetMode || "passive"
        resetTopCursors(0)
        if (wasDrilled) {
            deckStack = []
            stack.pop(null)
            carousel.snapTo(0, false)
        } else if (!wasOnNp) {
            carousel.snapTo(0, true)
        }
    }

    function resetTopCursors(focusedPageIndex) {
        for (let i = 0; i < topPages.length; i++) {
            const page = topPages[i]
            if (!page.deck) continue
            const items = pageVisibleCards(page)
            const lastIdx = items && items.length ? items.length - 1 : 0
            itemCursors[page.id] = i < focusedPageIndex ? lastIdx : 0
        }
        cursorRev++
    }

    function adjustVolume(delta) {
        const cur = Store.np.volume !== undefined && Store.np.volume !== null ? Store.np.volume : 60
        const next = Math.max(0, Math.min(100, cur + delta))
        if (next !== cur) {
            Store.np = Object.assign({}, Store.np, { volume: next })
            sendAction({ type: "set_volume", value: next })
        }
        volumePeek.peek()
    }

    // ── prefetch ────────────────────────────────────────────────
    function maybePrefetchTopPage(page) {
        const meta = Store.deckMeta[page.deck]
        if (!meta || !meta.hasMore || meta.pending) return
        const cards = Store.cards(page.deck)
        if (!cards) return
        if (cursorFor(page.id) >= cards.length - pagePrefetchThreshold) {
            meta.pending = true
            send({ type: "request_deck", deck_id: page.deck, offset: meta.nextOffset })
        }
    }

    function maybePrefetchDeck(entry) {
        const meta = Store.deckMeta[entry.deck]
        if (!meta || !meta.hasMore || meta.pending) return
        const cards = Store.cards(entry.deck)
        if (!cards) return
        if (entry.cursor >= cards.length - pagePrefetchThreshold) {
            meta.pending = true
            send({ type: "request_deck", deck_id: entry.deck, offset: meta.nextOffset })
        }
    }

    // ── encoder events (from backend) ───────────────────────────
    function clearPressHeld() {
        pressHeld = false
        pressHeldTwisted = false
        pressWatchdog.stop()
    }

    // ── input queue (carousel.js) ───────────────────────────────
    // Encoder events are applied one at a time, in order, and one that
    // needs a deck this UI hasn't received yet waits for it instead of
    // being dropped, so every UI applies the same events to the same data
    // and their cursors stay together.
    readonly property int deckWaitMs: 8000
    property var deckWaiters: ({})
    property var inputChain: Promise.resolve()

    function enqueueInput(fn) {
        inputChain = inputChain.then(fn).catch(e => console.error(e))
    }

    function waitForDeck(deckId) {
        return new Promise(resolve => {
            // Don't block input forever if the backend never answers.
            const timer = Qt.createQmlObject("import QtQuick; Timer {}", win)
            timer.interval = deckWaitMs
            let settled = false
            const done = () => {
                if (settled) return
                settled = true
                timer.stop()
                timer.destroy()
                resolve()
            }
            timer.triggered.connect(done)
            timer.start()
            if (!deckWaiters[deckId]) deckWaiters[deckId] = []
            deckWaiters[deckId].push(done)
        })
    }

    function deckArrived(deckId) {
        const waiters = deckWaiters[deckId]
        if (!waiters) return
        delete deckWaiters[deckId]
        waiters.forEach(done => done())
    }

    function deckNeededFor(ev) {
        const isRotate = ev.event === "rotate"
        if (!isRotate && ev.event !== "click") return null
        if (isRotate && pressHeld) return null
        if (atTop) {
            const page = topPages[pageIndex]
            if (page.kind === "now-playing") return null
            if (page.kind === "channel") return !isRotate && !Store.cards("live") ? "live" : null
            return page.deck && !Store.cards(page.deck) ? page.deck : null
        }
        const entry = deckStack[deckStack.length - 1]
        const cards = Store.cards(entry.deck)
        if (!cards) return entry.deck
        if (isRotate && ev.direction === "cw") {
            const meta = Store.deckMeta[entry.deck]
            if (meta && meta.hasMore && entry.cursor >= cards.length - 1) {
                if (!meta.pending) {
                    meta.pending = true
                    send({ type: "request_deck", deck_id: entry.deck, offset: meta.nextOffset })
                }
                return entry.deck
            }
        }
        return null
    }

    function handleEncoder(ev) {
        enqueueInput(() => {
            const deckId = deckNeededFor(ev)
            if (!deckId) return applyEncoderAs(ev)
            const before = Store.cards(deckId) ? Store.cards(deckId).length : -1
            return waitForDeck(deckId).then(() => {
                // Timed out on a next page: let the next turn ask again.
                const meta = Store.deckMeta[deckId]
                const cards = Store.cards(deckId)
                if (meta && cards && cards.length === before) meta.pending = false
                applyEncoderAs(ev)
            })
        })
    }

    // Every UI mirrors every encoder event, but the backend marks only one
    // `act` (the one the input came from; this screen for the physical
    // knob). Only that one sends play / pause / volume, so two UIs whose
    // cursors disagree can't race each other's plays.
    property bool eventActs: true

    function sendAction(msg) {
        if (eventActs) send(msg)
    }

    function applyEncoderAs(ev) {
        eventActs = ev.act !== false
        try {
            applyEncoder(ev)
        } finally {
            eventActs = true
        }
    }

    // A deck re-sent in full (e.g. Recent Listens after a new listen) can
    // reorder: keep each drilled-in cursor on the card it was on.
    function ingestDeck(msg) {
        const deckId = msg.deck_id
        const focusedIds = (msg.offset || 0) === 0
            ? deckStack.map(e => {
                const cards = e.deck === deckId ? Store.cards(deckId) : null
                return cards && cards[e.cursor] ? cards[e.cursor].id : undefined
            })
            : []
        Store.ingestDeck(msg)
        focusedIds.forEach((id, i) => {
            if (id === undefined) return
            const idx = (Store.cards(deckId) || []).findIndex(c => c.id === id)
            if (idx < 0) return
            deckStack[i].cursor = idx
            deckStack[i].item.focused = idx
        })
        deckArrived(deckId)
    }

    function applyEncoder(ev) {
        if (ev.event === "rotate") {
            const direction = ev.direction === "cw" ? "next" : "prev"
            if (pressHeld) {
                pressHeldTwisted = true
                adjustVolume((direction === "next" ? 1 : -1) * volumeStep)
            } else {
                moveCursor(direction)
            }
        } else if (ev.event === "press_start") {
            pressHeld = true
            pressHeldTwisted = false
            pressWatchdog.restart()
        } else if (ev.event === "click") {
            clearPressHeld()
            click()
        } else if (ev.event === "back") {
            backGesture()
        } else if (ev.event === "press_end") {
            clearPressHeld()
        }
    }

    Timer { id: pressWatchdog; interval: win.pressHeldWatchdogMs; onTriggered: win.clearPressHeld() }

    // ── WebSocket ───────────────────────────────────────────────
    function send(msg) {
        if (socket.status === WebSocket.Open) socket.sendTextMessage(JSON.stringify(msg))
    }

    WebSocket {
        id: socket
        url: win.backendUrl
        active: true
        onStatusChanged: (status) => {
            if (status === WebSocket.Open) {
                win.send({ type: "ready" })
                const seen = {}
                for (const p of win.topPages) {
                    if (p.deck && !seen[p.deck]) {
                        seen[p.deck] = true
                        win.send({ type: "request_deck", deck_id: p.deck, offset: 0 })
                    }
                }
            } else if (status === WebSocket.Closed || status === WebSocket.Error) {
                reconnect.restart()
            }
        }
        onTextMessageReceived: (message) => {
            let msg
            try { msg = JSON.parse(message) } catch (e) { return }
            if (msg.type === "encoder") win.handleEncoder(msg)
            else if (msg.type === "deck_data") win.ingestDeck(msg)
            else if (msg.type === "now_playing") Store.np = msg
            else if (msg.type === "receiver") {
                const was = Store.receiver.source
                Store.receiver = msg
                // AirPlay over: back to Now Playing (idle), passive mode.
                if (was && !msg.source) win.goToTopLevel()
            }
            else if (msg.type === "screen_dimmed") {
                // Queued behind input still waiting on a deck, so it lands
                // in the same order as in the other UIs.
                win.enqueueInput(() => {
                    const onNpTop = win.atTop && win.topPages[win.pageIndex].kind === "now-playing"
                    if (!onNpTop) win.goToTopLevel()
                })
            }
        }
    }
    Timer {
        id: reconnect
        interval: 500
        onTriggered: { socket.active = false; socket.active = true }
    }

    // ── layout ──────────────────────────────────────────────────
    // Rotation is applied in the scene: eglfs' own rotation setting
    // doesn't apply to Qt Quick windows.
    Item {
        id: stage
        readonly property bool sideways: win.uiRotation === 90 || win.uiRotation === 270
        width: sideways ? win.height : win.width
        height: sideways ? win.width : win.height
        anchors.centerIn: parent
        rotation: win.uiRotation
        focus: true

        // One fixed artwork decode size for the whole UI (see Theme).
        Binding { target: Theme; property: "artDecodeWidth"; value: Math.max(stage.width, stage.height) }

        // #screen — inset under the chrome, full-bleed in NP-passive.
        Item {
            id: screenArea
            property real insetTop: win.npPassive ? 0 : Theme.chromeH
            property real insetSide: win.npPassive ? 0 : 12
            Behavior on insetTop { NumberAnimation { duration: 480; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
            Behavior on insetSide { NumberAnimation { duration: 480; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
            x: insetSide
            y: insetTop
            width: stage.width - insetSide * 2
            height: stage.height - insetTop - insetSide
            clip: true

            StackView {
                id: stack
                anchors.fill: parent
                initialItem: carousel

                pushEnter: Transition { PropertyAction { property: "z"; value: 0 } NumberAnimation { property: "opacity"; from: 1; to: 1; duration: 320 } }
                pushExit: Transition { PropertyAction { property: "z"; value: 1 } NumberAnimation { property: "opacity"; from: 1; to: 0; duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
                popEnter: Transition { PropertyAction { property: "z"; value: 0 } NumberAnimation { property: "opacity"; from: 1; to: 1; duration: 320 } }
                popExit: Transition { PropertyAction { property: "z"; value: 1 } NumberAnimation { property: "opacity"; from: 1; to: 0; duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
            }

            // Rounded page corners without an offscreen mask: a thick
            // ink-coloured border whose inner edge has the page radius.
            Rectangle {
                readonly property real band: 24
                property real r: (win.npPassive || !win.atTop) ? 0 : 20
                Behavior on r { NumberAnimation { duration: 480; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
                anchors.fill: parent
                anchors.margins: -band
                radius: r + band
                color: "transparent"
                border.width: band
                border.color: Theme.ink
                z: 5
            }
        }

        // ── top-level carousel (vertical page slide) ────────────
        Item {
            id: carousel
            property bool animateSlide: true

            function snapTo(index, fade) {
                if (!fade) {
                    animateSlide = false
                    win.pageIndex = index
                    animateSlide = true
                    return
                }
                snapAnim.target = index
                snapAnim.restart()
            }

            SequentialAnimation {
                id: snapAnim
                property int target: 0
                NumberAnimation { target: pages; property: "opacity"; to: 0; duration: 160; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut }
                ScriptAction { script: { carousel.animateSlide = false; win.pageIndex = snapAnim.target; carousel.animateSlide = true } }
                NumberAnimation { target: pages; property: "opacity"; to: 1; duration: 480; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut }
            }

            Item {
                id: pages
                width: carousel.width
                height: carousel.height * win.topPages.length
                // Animate the page position, not y: y also depends on the
                // carousel height, which animates during the NP mode
                // change, and a Behavior on y would lag behind it and let
                // the neighbouring page peek in.
                property real pos: win.pageIndex
                Behavior on pos {
                    enabled: carousel.animateSlide
                    NumberAnimation { duration: 180; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeSlide }
                }
                y: -pos * carousel.height

                // Only the active page and its sliding neighbour render.
                component Slot: Item {
                    required property int slot
                    width: carousel.width
                    height: carousel.height
                    y: slot * carousel.height
                    visible: Math.abs(slot * carousel.height + pages.y) < carousel.height
                }

                Slot { slot: 0; NowPlayingPage { anchors.fill: parent } }
                Slot { slot: 1; ChannelPage { anchors.fill: parent; channelId: "channel-1" } }
                Slot { slot: 2; ChannelPage { anchors.fill: parent; channelId: "channel-2" } }
                Slot { slot: 3; ExplorePage { anchors.fill: parent; sliceStart: 0; sliceEnd: 2; focused: win.cursorFor("explore-1") } }
                Slot { slot: 4; ExplorePage { anchors.fill: parent; sliceStart: 2; sliceEnd: 4; focused: win.cursorFor("explore-2") } }
                Slot { slot: 5; ExplorePage { anchors.fill: parent; sliceStart: 4; sliceEnd: 6; focused: win.cursorFor("explore-3") } }
            }
        }

        Component {
            id: listPageComponent
            ListPage {}
        }

        // ── chrome bar ──────────────────────────────────────────
        // Above the receiver overlay too: the clock stays up, and the
        // mark says what's playing (Spotify's, or NTS's otherwise).
        Item {
            id: chrome
            width: stage.width
            height: Theme.chromeH
            z: 30
            readonly property string receiverSource: Store.receiver.source || ""
            Row {
                anchors.left: parent.left
                anchors.leftMargin: 18
                anchors.verticalCenter: parent.verticalCenter
                spacing: 10
                Image {
                    anchors.verticalCenter: parent.verticalCenter
                    source: chrome.receiverSource === "spotify" ? "assets/spotify-mark.png" : "assets/nts-mark.png"
                    sourceSize: Qt.size(24, 24)
                    width: 24; height: 24
                    fillMode: Image.PreserveAspectFit
                }
                MetaLabel {
                    anchors.verticalCenter: parent.verticalCenter
                    // A receiver's overlay is its Now Playing, whatever
                    // page is underneath.
                    text: chrome.receiverSource ? "NOW PLAYING"
                        : win.atTop ? win.topPages[win.pageIndex].label
                                    : Store.deckLabel(win.deckStack[win.deckStack.length - 1].deck)
                }
            }
            Row {
                anchors.right: parent.right
                anchors.rightMargin: 18
                anchors.verticalCenter: parent.verticalCenter
                spacing: 10
                Row {
                    anchors.verticalCenter: parent.verticalCenter
                    spacing: 8
                    opacity: (win.npPassive || chrome.receiverSource) ? 0 : 1
                    Behavior on opacity { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
                    Repeater {
                        model: win.topPages.length
                        Rectangle {
                            required property int index
                            readonly property bool on: index === win.pageIndex
                            width: 5; height: 5; radius: 2.5
                            color: on ? Theme.accent : Theme.paperSoft
                            scale: on ? 1.4 : 1
                            Behavior on scale { NumberAnimation { duration: 220 } }
                            Behavior on color { ColorAnimation { duration: 220 } }
                        }
                    }
                }
                MetaLabel {
                    id: clock
                    anchors.verticalCenter: parent.verticalCenter
                    text: "--:--"
                    Timer {
                        interval: 1000; running: true; repeat: true; triggeredOnStart: true
                        onTriggered: {
                            const t = Qt.formatTime(new Date(), "HH:mm")
                            if (clock.text !== t) clock.text = t
                        }
                    }
                }
            }
        }

        // ── volume peek ─────────────────────────────────────────
        Item {
            id: volumePeek
            z: 11
            x: Theme.pagePadX
            width: stage.width - Theme.pagePadX * 2
            height: 20
            property bool shown: false
            y: stage.height - 14 - height + (shown ? 0 : 12)
            opacity: shown ? 1 : 0
            Behavior on opacity { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
            Behavior on y { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
            readonly property int vol: Store.np.volume !== undefined && Store.np.volume !== null ? Store.np.volume : 60

            function peek() { shown = true; peekTimer.restart() }
            Timer { id: peekTimer; interval: win.volumePeekMs; onTriggered: volumePeek.shown = false }

            Rectangle {
                anchors.left: parent.left
                anchors.right: volLabel.left
                anchors.rightMargin: 16
                anchors.verticalCenter: parent.verticalCenter
                height: 2
                color: Theme.paperFaint
                Rectangle {
                    height: parent.height
                    width: parent.width * volumePeek.vol / 100
                    color: Theme.paper
                    Behavior on width { NumberAnimation { duration: 220; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
                }
            }
            MetaLabel {
                id: volLabel
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                width: Math.max(64, implicitWidth)
                horizontalAlignment: Text.AlignRight
                text: "VOL " + volumePeek.vol
            }
        }

        // ── receiver overlay (above the volume peek, below chrome) ─
        ReceiverOverlay {
            anchors.fill: parent
            z: 20
            // ws://host:port/ws -> http://host:port
            backendBase: win.backendUrl.replace(/^ws(s?):/, "http$1:").replace(/\/ws\/?$/, "")
        }

        // ── keyboard / wheel stand-in for the encoder (dev) ─────
        // Same protocol as the browser stub: events go to the backend,
        // which broadcasts them back to every client.
        property bool keyDown: false
        property bool keyTwisted: false
        property bool keyBackFired: false
        Timer {
            id: holdTimer
            interval: win.pressHoldMs
            onTriggered: if (!stage.keyTwisted) { stage.keyBackFired = true; win.send({ type: "encoder", event: "back" }) }
        }
        function rotateKey(dir) {
            if (keyDown) keyTwisted = true
            win.send({ type: "encoder", event: "rotate", direction: dir, velocity: 1 })
        }
        Keys.onPressed: (e) => {
            if (e.key === Qt.Key_Left || e.key === Qt.Key_Up) { rotateKey("ccw"); e.accepted = true }
            else if (e.key === Qt.Key_Right || e.key === Qt.Key_Down) { rotateKey("cw"); e.accepted = true }
            else if ((e.key === Qt.Key_Return || e.key === Qt.Key_Enter) && !e.isAutoRepeat && !keyDown) {
                keyDown = true; keyBackFired = false; keyTwisted = false
                win.send({ type: "encoder", event: "press_start" })
                holdTimer.restart()
                e.accepted = true
            } else if (e.key === Qt.Key_Escape) {
                win.send({ type: "encoder", event: "back" }); e.accepted = true
            }
        }
        Keys.onReleased: (e) => {
            if ((e.key === Qt.Key_Return || e.key === Qt.Key_Enter) && !e.isAutoRepeat) {
                holdTimer.stop()
                win.send({ type: "encoder", event: (keyTwisted || keyBackFired) ? "press_end" : "click" })
                keyDown = false; keyBackFired = false; keyTwisted = false
                e.accepted = true
            }
        }
        WheelHandler {
            property real accum: 0
            acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
            onWheel: (ev) => {
                accum += -ev.angleDelta.y
                while (Math.abs(accum) >= 120) {
                    win.send({ type: "encoder", event: "rotate", direction: accum > 0 ? "cw" : "ccw", velocity: 1 })
                    accum -= accum > 0 ? 120 : -120
                }
            }
        }
    }
}
