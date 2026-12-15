package me.jman.parser

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonPrimitive
import java.io.File
import java.io.IOException
import java.net.URL
import java.time.Instant
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.time.format.DateTimeParseException
import java.util.concurrent.ConcurrentHashMap

private val URL.effectivePort: Int get() = if (port == -1) defaultPort else port

internal class ProviderCooldown(origin: String) : IOException("Provider cooldown active for $origin")

// Match scripts/git_hosts.py:cooldown_key, including default ports and bracketed IPv6 hosts.
private val URL.providerOrigin: String get() = "${protocol.lowercase()}://${host.lowercase()}:$effectivePort"
private val responseDeadlines = ConcurrentHashMap<String, Long>()

internal fun providerDeadline(retryAfter: String?, reset: String?, now: Long = Instant.now().epochSecond): Long? {
    fun decimal(value: String) = value.takeIf { it.all { c -> c in '0'..'9' } }?.toLongOrNull()
    val retry = retryAfter?.trim().orEmpty()
    val delay = decimal(retry)
    val retryAt = when {
        retry.isEmpty() -> null
        delay != null -> delay.takeIf { it <= Long.MAX_VALUE - now }?.plus(now)
        else -> try {
            ZonedDateTime.parse(retry, DateTimeFormatter.RFC_1123_DATE_TIME).toEpochSecond()
        } catch (_: DateTimeParseException) { null }
    }
    val resetAt = reset?.trim()?.let(::decimal)
    return maxOf(retryAt ?: 0, resetAt ?: 0).takeIf { it > now }
}

internal fun URL.deferProvider(retryAfter: String?, reset: String?, rateLimited: Boolean) {
    // Match discovery's first backoff when a rate limit has no usable deadline.
    val deadline = providerDeadline(retryAfter, reset)
        ?: if (rateLimited) Instant.now().epochSecond + 60 else return
    val origin = providerOrigin
    // Concurrent responses may extend, but never shorten, another worker's wait.
    responseDeadlines.merge(origin, deadline, ::maxOf)
    throw ProviderCooldown(origin)
}

internal fun discoveryCooldowns(
    handoff: File = File(catalogProjectRoot(), "internal/provider-cooldowns.json")
): JsonObject? {
    if (!handoff.isFile) return null
    return try {
        Json.parseToJsonElement(handoff.readText()) as? JsonObject
    } catch (_: IOException) {
        null
    } catch (_: IllegalArgumentException) {
        null
    }
}

internal fun URL.providerCoolingDown(deadlines: JsonObject?): Boolean {
    val origin = providerOrigin
    val now = Instant.now().epochSecond
    if ((responseDeadlines[origin] ?: 0) > now) return true
    val deadline = deadlines?.get(origin) as? JsonPrimitive ?: return false
    return !deadline.isString && (deadline.content.toLongOrNull() ?: return false) > now
}

internal fun URL.checkProviderCooldown(handoff: File) {
    if (providerCoolingDown(discoveryCooldowns(handoff))) throw ProviderCooldown(providerOrigin)
}

internal class OriginHeaders(private val origin: URL, private val headers: Map<String, String>) {
    fun forUrl(target: URL): Map<String, String> {
        // URL.equals and URL.sameFile can resolve hostnames through DNS.
        val sameOrigin = origin.userInfo == null && target.userInfo == null &&
            !origin.host.isNullOrBlank() && origin.host.lowercase() == target.host?.lowercase() &&
            origin.protocol.equals(target.protocol, ignoreCase = true) && origin.effectivePort == target.effectivePort
        return if (sameOrigin) headers else emptyMap()
    }
}

private fun configuredGitHosts(): JsonObject? =
    File(catalogProjectRoot(), "config/git-hosts.json").takeIf { it.isFile }?.let {
        runCatching { Json.parseToJsonElement(it.readText()) as? JsonObject }.getOrNull()
    }

internal fun gitHostKind(authority: String, configured: JsonObject? = configuredGitHosts()): String? {
    val normalized = authority.lowercase()
    return configured?.get(normalized)?.jsonPrimitive?.content ?: when (normalized) {
        "github.com", "api.github.com" -> "github"
        "gitlab.com" -> "gitlab"
        "codeberg.org", "gitea.com" -> "gitea"
        else -> null
    }
}

internal data class GitHostMatch(val authority: String, val kind: String, val tokenKeys: List<String>)

/** Resolve the exact host kind first, even when its default-port alias names another provider. */
internal fun resolveGitHost(
    authority: String, host: String, port: Int, defaultPort: Int, hosts: JsonObject?,
): GitHostMatch? {
    val keys = if (port == -1 || port == defaultPort) {
        listOf(authority, host, "$host:$defaultPort").distinct()
    } else listOf(authority)
    val configured = hosts ?: configuredGitHosts()
    return keys.firstNotNullOfOrNull { key ->
        gitHostKind(key, configured)?.let { GitHostMatch(key, it, keys) }
    }
}

internal fun gitHostHeaders(
    url: URL,
    tokens: String? = System.getenv("GIT_HOST_TOKENS"),
    hosts: JsonObject? = null,
): Map<String, String> {
    if (!url.protocol.equals("https", ignoreCase = true) || url.userInfo != null) return emptyMap()
    val authority = url.authority?.lowercase()?.takeIf(String::isNotBlank) ?: return emptyMap()
    val host = url.host?.lowercase()?.takeIf(String::isNotBlank) ?: return emptyMap()
    val defaultHost = host.takeIf { url.effectivePort == 443 }
    val match = resolveGitHost(authority, host, url.port, 443, hosts) ?: return emptyMap()
    val scoped = tokens?.takeIf { it.isNotBlank() }?.let {
        runCatching {
            val configured = Json.parseToJsonElement(it) as? JsonObject ?: return@runCatching null
            // Discovery scopes repositories to github.com. An explicit API token still takes precedence.
            val keys = if (defaultHost == "api.github.com" && match.kind == "github") {
                match.tokenKeys + listOf("github.com", "github.com:443")
            } else match.tokenKeys
            keys.firstNotNullOfOrNull { key -> configured[key]?.jsonPrimitive?.content }
        }.getOrNull()
    }
    val token = scoped ?: when (defaultHost) {
        "github.com", "api.github.com" -> sequenceOf(System.getenv("GH_PAT"), System.getenv("GIT_TOKEN"))
            .filterNotNull().firstOrNull(String::isNotBlank)
        "gitlab.com" -> System.getenv("GITLAB_TOKEN")
        else -> null
    }
    // The JDK includes the rejected header value in its validation exception.
    if (token.isNullOrEmpty() || token.any { it !in '!'..'~' }) return emptyMap()
    return if (match.kind == "gitlab") mapOf("PRIVATE-TOKEN" to token)
        else mapOf("Authorization" to "Bearer $token")
}
