// Copyright 2026 Pawan Kumar Rajotiya
// SPDX-License-Identifier: Apache-2.0

package com.example.androidsample

object ClockProvider {
    fun currentHour(): Int = 12
}

class GreetingFormatter {
    fun format(name: String): String {
        val trimmed = name.trim().ifEmpty { "Developer" }
        val prefix = if (ClockProvider.currentHour() < 12) "Good morning" else "Hello"
        return "$prefix, $trimmed"
    }
}
