#pragma once

#include <QJsonObject>
#include <QObject>
#include <QProcess>
#include <QProcessEnvironment>
#include <QStringList>

// An img2mesh worker: one long-lived process that keeps its models loaded and
// speaks JSON lines over stdin/stdout. There are two kinds, and they never run
// together (one graphics card does not hold both): `img2mesh --serve` makes
// models, `img2mesh --picture-serve` makes the picture a description is built from.
class Engine : public QObject {
    Q_OBJECT

public:
    enum class State { Off, Loading, Ready, Failed };

    enum class Kind { Models, Pictures };
    explicit Engine(QObject *parent = nullptr, Kind kind = Kind::Models);
    ~Engine() override;

    State state() const { return m_state; }
    QString message() const { return m_message; }

    // Starts the worker if it is not already running. Returns false (and goes
    // to Failed) when no engine command can be found.
    // `quality` is the one the engine loads its models for up front.
    bool ensureStarted(const QString &quality);
    bool running() const;
    void send(const QJsonObject &command);
    void stop();

    // $OMAMESH_ENGINE, else `img2mesh` on PATH. Empty when neither exists.
    static QString findCommand(const QProcessEnvironment &env);
    // One protocol line → object; an empty object for anything that is not one.
    static QJsonObject parseLine(const QByteArray &line);

signals:
    void stateChanged();
    void received(const QJsonObject &event);
    // The worker went away while it should have been running.
    void lost(const QString &message);

private:
    void setState(State state, const QString &message = QString());
    void readStdout();
    void readStderr();

    Kind m_kind;
    QProcess *m_process = nullptr;
    QByteArray m_stdoutBuffer;
    QStringList m_stderrTail;
    State m_state = State::Off;
    QString m_message;
    bool m_stopping = false;
};
