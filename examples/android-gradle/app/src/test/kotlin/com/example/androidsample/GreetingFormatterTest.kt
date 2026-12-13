// Copyright 2026 Pawan Kumar Rajotiya
// SPDX-License-Identifier: Apache-2.0

package com.example.androidsample

import io.mockk.every
import io.mockk.mockkObject
import io.mockk.unmockkAll
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Test

class GreetingFormatterTest {

    @After
    fun tearDown() {
        unmockkAll()
    }

    @Test
    fun formatUsesMorningGreetingBeforeNoon() {
        mockkObject(ClockProvider)
        every { ClockProvider.currentHour() } returns 9

        val result = GreetingFormatter().format("Alex")

        assertEquals("Good morning, Alex", result)
    }

    @Test
    fun formatFallsBackWhenNameBlank() {
        mockkObject(ClockProvider)
        every { ClockProvider.currentHour() } returns 14

        val result = GreetingFormatter().format("   ")

        assertEquals("Hello, Developer", result)
    }
}
