<?php
/**
 * CuePlayback (QPB) contact form handler for cPanel / PHP mail().
 *
 * - Accepts POST only, from this site's own pages (Origin / Referer host check).
 * - Sends to one fixed address; the visitor's email is used only as Reply-To,
 *   after validation and with CR/LF removed, so the form cannot be turned into a relay.
 * - Spam filters: hidden honeypot field, minimum fill time, per-IP rate limit.
 * - Answers JSON to fetch() requests and redirects back to contact.html otherwise.
 * - Stores nothing except a short-lived hashed-IP counter for the rate limit.
 *
 * Works on PHP 7.4 and 8.x. If the host's mail() is unavailable the visitor is
 * offered a prefilled mailto: link instead (see assets/js/main.js).
 */
declare(strict_types=1);

const CONTACT_TO   = 'admin@610-ventures.com';
const CONTACT_FROM = 'no-reply@cueplayback.net';     // must be a mailbox/domain this server may send as
const SITE_HOST    = 'cueplayback.net';
const MAX_PER_HOUR = 5;                               // messages per visitor IP per hour
const MIN_SECONDS  = 3;                               // faster than this is a bot
const TOPICS = [
    'Technical support', 'Sales & subscriptions', 'Licensing & EULA',
    'Partnerships & press', 'Privacy request', 'Other',
];

header('X-Content-Type-Options: nosniff');
header('Referrer-Policy: same-origin');
header('Cache-Control: no-store');

$wantsJson = stripos($_SERVER['HTTP_ACCEPT'] ?? '', 'application/json') !== false;

function respond(bool $ok, string $message, int $status, bool $json): void
{
    http_response_code($status);
    if ($json) {
        header('Content-Type: application/json; charset=utf-8');
        echo json_encode($ok ? ['ok' => true] : ['ok' => false, 'error' => $message], JSON_UNESCAPED_UNICODE);
    } else {
        header('Location: contact.html?' . ($ok ? 'sent=1' : 'error=1') . '#contact-form', true, 303);
    }
    exit;
}

function clean_line(string $value, int $max): string
{
    $value = preg_replace('/[\x00-\x1F\x7F]+/u', ' ', $value) ?? '';   // no CR/LF/control chars
    $value = trim(preg_replace('/\s+/u', ' ', $value) ?? '');
    return function_exists('mb_substr') ? mb_substr($value, 0, $max) : substr($value, 0, $max);
}

function text_length(string $value): int
{
    return function_exists('mb_strlen') ? mb_strlen($value) : strlen($value);
}

function same_site(string $url): bool
{
    $host = strtolower((string) parse_url($url, PHP_URL_HOST));
    $self = strtolower(explode(':', $_SERVER['HTTP_HOST'] ?? '')[0]);
    return $host !== '' && ($host === $self || $host === SITE_HOST || $host === 'www.' . SITE_HOST);
}

// ---- method & origin --------------------------------------------------------
if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
    header('Allow: POST');
    if (!$wantsJson) {
        header('Location: contact.html', true, 303);   // someone opened the handler URL directly
        exit;
    }
    respond(false, 'Please use the contact form.', 405, $wantsJson);
}
$origin = $_SERVER['HTTP_ORIGIN'] ?? ($_SERVER['HTTP_REFERER'] ?? '');
if ($origin !== '' && !same_site($origin)) {
    respond(false, 'This form only accepts messages sent from cueplayback.net.', 403, $wantsJson);
}

// ---- spam traps (answer "ok" so bots learn nothing) ---------------------------
if (trim((string) ($_POST['website'] ?? '')) !== '') {
    respond(true, '', 200, $wantsJson);
}
$started = (int) ($_POST['form_started'] ?? 0);
$elapsed = time() - $started;           // stamped by the visitor's browser clock, so allow for skew
if ($started > 0 && $elapsed >= 0 && $elapsed < MIN_SECONDS) {
    respond(true, '', 200, $wantsJson);
}

// ---- validation ------------------------------------------------------------------
$name    = clean_line((string) ($_POST['name'] ?? ''), 100);
$email   = clean_line((string) ($_POST['email'] ?? ''), 254);
$topic   = (string) ($_POST['topic'] ?? '');
$os      = clean_line((string) ($_POST['os'] ?? ''), 40);
$version = clean_line((string) ($_POST['version'] ?? ''), 20);
$message = str_replace(["\r\n", "\r"], "\n", (string) ($_POST['message'] ?? ''));
$message = trim(preg_replace('/[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]+/u', '', $message) ?? '');

if ($name === '') {
    respond(false, 'Please enter your name.', 422, $wantsJson);
}
if (!filter_var($email, FILTER_VALIDATE_EMAIL)) {
    respond(false, 'Please enter a valid email address.', 422, $wantsJson);
}
if (!in_array($topic, TOPICS, true)) {
    respond(false, 'Please choose a topic.', 422, $wantsJson);
}
$len = text_length($message);
if ($len < 10 || $len > 5000) {
    respond(false, 'Please write a message between 10 and 5,000 characters.', 422, $wantsJson);
}

// ---- rate limit (hashed IP, one small file per visitor, expires after an hour) ------
$ip  = $_SERVER['REMOTE_ADDR'] ?? 'unknown';
$dir = rtrim(sys_get_temp_dir(), '/\\') . DIRECTORY_SEPARATOR . 'cueplayback-contact';
if (!is_dir($dir)) {
    @mkdir($dir, 0700, true);
}
$bucket = $dir . DIRECTORY_SEPARATOR . hash('sha256', $ip . '|' . SITE_HOST) . '.json';
$recent = [];
if (is_file($bucket)) {
    $stored = json_decode((string) @file_get_contents($bucket), true);
    if (is_array($stored)) {
        $recent = array_values(array_filter($stored, function ($t) {
            return is_int($t) && $t > time() - 3600;
        }));
    }
}
if (count($recent) >= MAX_PER_HOUR) {
    respond(false, 'Too many messages from your connection. Please try again later or email us directly.', 429, $wantsJson);
}

// ---- send ----------------------------------------------------------------------------
$subjectText = '[CuePlayback] ' . $topic . ' — ' . $name;
$subject = function_exists('mb_encode_mimeheader')
    ? mb_encode_mimeheader($subjectText, 'UTF-8', 'B', "\r\n")
    : '=?UTF-8?B?' . base64_encode($subjectText) . '?=';

$body = $message . "\n\n" . str_repeat('-', 40) . "\n"
    . 'Name:    ' . $name . "\n"
    . 'Email:   ' . $email . "\n"
    . 'Topic:   ' . $topic . "\n"
    . ($os !== '' ? 'System:  ' . $os . "\n" : '')
    . ($version !== '' ? 'Version: ' . $version . "\n" : '')
    . 'Sent:    ' . gmdate('Y-m-d H:i') . " UTC via cueplayback.net/contact.html\n";

$fromName = function_exists('mb_encode_mimeheader')
    ? mb_encode_mimeheader('CuePlayback Website', 'UTF-8', 'B', "\r\n")
    : 'CuePlayback Website';
$headers = implode("\r\n", [
    'From: ' . $fromName . ' <' . CONTACT_FROM . '>',
    'Reply-To: ' . $email,
    'MIME-Version: 1.0',
    'Content-Type: text/plain; charset=UTF-8',
    'Content-Transfer-Encoding: 8bit',
    'X-Mailer: cueplayback.net contact form',
]);

$sent = function_exists('mail') && @mail(CONTACT_TO, $subject, $body, $headers, '-f' . CONTACT_FROM);
if (!$sent) {
    respond(false, 'The mail service is unavailable.', 503, $wantsJson);
}

$recent[] = time();
@file_put_contents($bucket, json_encode($recent), LOCK_EX);
respond(true, '', 200, $wantsJson);
