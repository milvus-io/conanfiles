cmake_minimum_required(VERSION 3.10)
project(test_package LANGUAGES C CXX)

find_package(geos CONFIG REQUIRED geos_c)
find_package(Threads REQUIRED)

add_executable(${PROJECT_NAME} test_package.c)
target_link_libraries(${PROJECT_NAME} PRIVATE GEOS::geos_c)

add_executable(${PROJECT_NAME}_threads test_package_threads.cpp)
target_link_libraries(${PROJECT_NAME}_threads PRIVATE GEOS::geos_c Threads::Threads)
target_compile_features(${PROJECT_NAME}_threads PRIVATE cxx_std_14)
